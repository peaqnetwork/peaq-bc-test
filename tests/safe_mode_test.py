import os
import time
import unittest

import pytest
from substrateinterface import SubstrateInterface, Keypair
from substrateinterface.exceptions import SubstrateRequestException
from web3 import Web3

from peaq.utils import ExtrinsicBatch, wait_for_n_blocks
from substrateinterface.base import ExtrinsicReceipt
from substrateinterface.utils.hasher import blake2_256
from tools.constants import WS_URL, ETH_URL, KP_GLOBAL_SUDO, TOKEN_NUM_BASE_DEV
from tools.constants import BLOCK_GENERATE_TIME, UPGRADE_TIMEOUT, UPGRADE_WAIT_BLOCKS
from tools.monkey.monkey_reorg_batch import _backtrace_blocks_by_extrinsic
from tools.peaq_eth_utils import get_eth_chain_id, get_eth_info, sign_and_submit_evm_transaction
from tools.runtime_upgrade import wait_relay_upgrade_block
from tools.utils import batch_fund, exist_pallet

# Optional: a wasm with a higher spec_version, used to prove a runtime upgrade
# still goes through while safe mode is on. The test is skipped without it.
UPGRADE_WASM_PATH = os.environ.get('SAFE_MODE_UPGRADE_WASM')

EVM_CALLS = [
    ('Ethereum', 'transact'),
    ('EVM', 'call'),
    ('EVM', 'create'),
    ('EVM', 'create2'),
    ('EVM', 'withdraw'),
]
SAFE_MODE_BLOCKS = 20
# Finalized trails the best block by a few blocks on the local network.
FINALITY_LAG_BLOCKS = 10
# SafeModePauseListEnterDuration: how long an entry by a pause list account lasts.
PAUSE_LIST_ENTER_BLOCKS = 1200


def submit(substrate, kp, module, function, params):
    # A plain extrinsic: ExtrinsicBatch wraps calls in Utility.batch_all, which safe mode filters.
    call = substrate.compose_call(module, function, params)
    extrinsic = substrate.create_signed_extrinsic(call=call, keypair=kp, era={'period': 64})
    try:
        return substrate.submit_extrinsic(extrinsic, wait_for_inclusion=True, wait_for_finalization=False)
    except SubstrateRequestException as e:
        # The tip can reorg on the test network, and a transaction can land later than the
        # patched submit_extrinsic waits for; recover the receipt the same way
        # monkey_reorg_batch does for ExtrinsicBatch. Pool rejections are re-raised.
        if 'should retry' not in str(e) and 'is not included in the block' not in str(e):
            raise
        for _ in range(4):
            wait_for_n_blocks(substrate, 4)
            tx_identifier = _backtrace_blocks_by_extrinsic(substrate, extrinsic.extrinsic_hash.hex())
            if tx_identifier:
                receipt = ExtrinsicReceipt.create_from_extrinsic_identifier(substrate, tx_identifier)
                receipt.retrieve_extrinsic()
                return receipt
        raise


def sudo_result(receipt):
    events = [e.value for e in receipt.triggered_events]
    return [e for e in events if e['event_id'] == 'Sudid'][0]['attributes']['sudo_result']


def module_error_name(substrate, result):
    error = result['Err']['Module']
    return substrate.metadata.get_module_error(
        module_index=error['index'], error_index=int(error['error'][2:4], 16)).name


def sudo(substrate, module, function, params):
    inner = substrate.compose_call(module, function, params)
    receipt = submit(substrate, KP_GLOBAL_SUDO, 'Sudo', 'sudo', {'call': inner.value})
    assert receipt.is_success, f'sudo {module}.{function} failed: {receipt.error_message}'
    assert 'Ok' in sudo_result(receipt), f'sudo {module}.{function}: {sudo_result(receipt)}'
    return receipt


def sudo_batch(substrate, calls):
    batch = ExtrinsicBatch(substrate, KP_GLOBAL_SUDO)
    for module, function, params in calls:
        batch.compose_sudo_call(module, function, params)
    receipt = batch.execute()
    assert receipt.is_success, f'sudo batch failed: {receipt.error_message}'
    return receipt


def upgrade_runtime(substrate, wasm_path):
    # The calls of tools.runtime_upgrade.send_upgrade_call, sent one at a time
    # because its ExtrinsicBatch (Utility.batch_all) is filtered in safe mode.
    with open(wasm_path, 'rb') as f:
        code = f.read()
    sudo(substrate, 'System', 'authorize_upgrade', {'code_hash': f'0x{blake2_256(code).hex()}'})
    # Anyone may apply an authorised upgrade, so send it unsigned: the pool has to accept it
    # while safe mode is on, not only when it comes wrapped in sudo.
    call = substrate.compose_call('System', 'apply_authorized_upgrade', {'code': code})
    submit_raw(substrate, substrate.create_unsigned_extrinsic(call))
    # Applying it clears the authorisation.
    wait_until(substrate, lambda: substrate.query('System', 'AuthorizedUpgrade').value is None,
               FINALITY_LAG_BLOCKS)
    wait_relay_upgrade_block()
    wait_for_n_blocks(substrate, UPGRADE_WAIT_BLOCKS, UPGRADE_TIMEOUT)


def submit_raw(substrate, extrinsic):
    # Without waiting for a block: the fee bookkeeping that tests/substrate_utils.py patches into
    # submit_extrinsic needs an included, signed extrinsic. A pool rejection raises.
    accepted = substrate.rpc_request('author_submitExtrinsic', [str(extrinsic.data)])
    assert accepted['result'] == f'0x{extrinsic.extrinsic_hash.hex()}', accepted


def wait_until(substrate, condition, blocks):
    # Block by block, failing after about `blocks` blocks so a stuck chain cannot hang the run.
    deadline = time.time() + blocks * BLOCK_GENERATE_TIME * 3
    while not condition():
        assert time.time() < deadline, f'still waiting after about {blocks} blocks'
        wait_for_n_blocks(substrate, 1)


def is_entered(substrate):
    return substrate.query('SafeMode', 'EnteredUntil').value is not None


def best_block(substrate):
    return substrate.get_block_number(substrate.get_chain_head())


def finalized_block(substrate):
    return substrate.get_block_number(substrate.get_chain_finalised_head())


@pytest.mark.substrate
class TestSafeMode(unittest.TestCase):
    def setUp(self):
        self.substrate = SubstrateInterface(url=WS_URL)
        if not exist_pallet(self.substrate, 'SafeMode'):
            self.skipTest('SafeMode pallet is not in this runtime')
        self.w3 = Web3(Web3.HTTPProvider(ETH_URL))
        self.eth_chain_id = get_eth_chain_id(self.substrate)
        self.kp_user = Keypair.create_from_mnemonic(Keypair.generate_mnemonic())
        self.kp_dst = Keypair.create_from_mnemonic(Keypair.generate_mnemonic())
        self.kp_eth = get_eth_info()
        batch = ExtrinsicBatch(self.substrate, KP_GLOBAL_SUDO)
        batch_fund(batch, self.kp_user, 100 * TOKEN_NUM_BASE_DEV)
        batch_fund(batch, self.kp_eth['substrate'], 100 * TOKEN_NUM_BASE_DEV)
        receipt = batch.execute()
        self.assertTrue(receipt.is_success, receipt.error_message)

    def tearDown(self):
        # Never leave the chain in safe mode or with paused calls for later tests.
        try:
            if is_entered(self.substrate):
                sudo(self.substrate, 'SafeMode', 'force_exit', {})
        finally:
            self._unpause_evm_calls()

    def _unpause_evm_calls(self):
        paused = [
            (module, function) for module, function in EVM_CALLS
            if self.substrate.query('TxPause', 'PausedCalls', [(module, function)]).value is not None
        ]
        if paused:
            sudo_batch(self.substrate, [
                ('TxPause', 'unpause', {'ident': (module, function)})
                for module, function in paused
            ])

    def _free(self, kp):
        return self.substrate.query('System', 'Account', [kp.ss58_address]).value['data']['free']

    def _transfer(self):
        return submit(self.substrate, self.kp_user, 'Balances', 'transfer_keep_alive', {
            'dest': self.kp_dst.ss58_address,
            'value': TOKEN_NUM_BASE_DEV,
        })

    def _evm_transfer(self):
        tx = {
            'from': self.kp_eth['eth'],
            'to': Web3.to_checksum_address('0x' + '22' * 20),
            'value': 1,
            # sign_and_submit_evm_transaction appends to 'data' when it resends.
            'data': '0x',
            'gas': 25000,
            'gasPrice': self.w3.eth.gas_price,
            'nonce': self.w3.eth.get_transaction_count(self.kp_eth['eth']),
            'chainId': self.eth_chain_id,
        }
        return sign_and_submit_evm_transaction(tx, self.w3, self.kp_eth['kp'])

    def _assert_transfer_rejected(self):
        with self.assertRaises(SubstrateRequestException) as ctx:
            self._transfer()
        self.assertIn('Transaction call is not expected', str(ctx.exception))

    def _assert_evm_rejected(self):
        # The eth RPC reports the pool's call-filter rejection as a generic
        # "unknown error", so check the tx never ran instead of the message.
        nonce = self.w3.eth.get_transaction_count(self.kp_eth['eth'])
        with self.assertRaises(ValueError):
            self._evm_transfer()
        self.assertEqual(self.w3.eth.get_transaction_count(self.kp_eth['eth']), nonce)

    def test_safe_mode_stops_users_but_not_sudo(self):
        sudo(self.substrate, 'SafeMode', 'force_enter', {})
        self.assertTrue(is_entered(self.substrate))

        start = best_block(self.substrate)
        self._assert_transfer_rejected()
        self._assert_evm_rejected()

        # sudo keeps working: move funds with a call users can no longer make
        sudo(self.substrate, 'Balances', 'force_set_balance', {
            'who': self.kp_dst.ss58_address,
            'new_free': 7 * TOKEN_NUM_BASE_DEV,
        })
        after = self.substrate.query('System', 'Account', [self.kp_dst.ss58_address])
        self.assertEqual(after['data']['free'].value, 7 * TOKEN_NUM_BASE_DEV)

        # the chain keeps producing blocks and the relay chain keeps finalizing them
        deadline = time.time() + (SAFE_MODE_BLOCKS + FINALITY_LAG_BLOCKS) * BLOCK_GENERATE_TIME * 3
        while finalized_block(self.substrate) < start + SAFE_MODE_BLOCKS and time.time() < deadline:
            time.sleep(BLOCK_GENERATE_TIME)
        self.assertGreaterEqual(finalized_block(self.substrate), start + SAFE_MODE_BLOCKS)

        sudo(self.substrate, 'SafeMode', 'force_exit', {})
        self.assertFalse(is_entered(self.substrate))
        receipt = self._transfer()
        self.assertTrue(receipt.is_success, receipt.error_message)
        self.assertEqual(self._evm_transfer().status, 1)

    def test_pause_list_account_can_only_enter(self):
        if not exist_pallet(self.substrate, 'SafeModePauseList'):
            self.skipTest('SafeModePauseList pallet is not in this runtime')
        user = self.kp_user.ss58_address
        self.assertNotIn(user, self._pause_list())
        # Registered before add_member: its submit can raise and the tx still land later.
        self.addCleanup(self._remove_from_pause_list, user)
        sudo(self.substrate, 'SafeModePauseList', 'add_member', {'who': user})

        receipt = submit(self.substrate, self.kp_user, 'SafeMode', 'force_enter', {})
        self.assertTrue(receipt.is_success, receipt.error_message)
        until = self.substrate.query('SafeMode', 'EnteredUntil').value
        self.assertEqual(
            until, self.substrate.get_block_number(receipt.block_hash) + PAUSE_LIST_ENTER_BLOCKS)
        self._assert_transfer_rejected()

        # The list gives no other right.
        for function in ('force_extend', 'force_exit'):
            self._assert_pause_list_cannot(function, until)

    def _pause_list(self):
        return self.substrate.query('SafeModePauseList', 'Members').value

    def _remove_from_pause_list(self, user):
        # Root manages the list during the pause too; tearDown has already ended the pause.
        if user in self._pause_list():
            sudo(self.substrate, 'SafeModePauseList', 'remove_member', {'who': user})

    def _assert_pause_list_cannot(self, function, until):
        try:
            receipt = submit(self.substrate, self.kp_user, 'SafeMode', function, {})
        except SubstrateRequestException as e:
            # Refused by the pool, or lost to a tip reorg: it did not run either way,
            # and the state check below catches a late inclusion that did.
            self.assertTrue(any(s in str(e) for s in (
                'not included', 'Transaction call is not expected', 'Invalid Transaction')), str(e))
        else:
            self.assertFalse(receipt.is_success, f'a pause list account could {function}')
            self.assertEqual(receipt.error_message['name'], 'BadOrigin')
        wait_for_n_blocks(self.substrate, 2)
        self.assertEqual(self.substrate.query('SafeMode', 'EnteredUntil').value, until)

    def test_tx_pause_stops_only_evm(self):
        sudo_batch(self.substrate, [
            ('TxPause', 'pause', {'full_name': (module, function)})
            for module, function in EVM_CALLS
        ])
        for call in EVM_CALLS:
            self.assertIsNotNone(self.substrate.query('TxPause', 'PausedCalls', [call]).value)

        self._assert_evm_rejected()
        receipt = self._transfer()
        self.assertTrue(receipt.is_success, receipt.error_message)

        sudo_batch(self.substrate, [
            ('TxPause', 'unpause', {'ident': (module, function)})
            for module, function in EVM_CALLS
        ])
        self.assertEqual(self._evm_transfer().status, 1)

    def test_whitelisted_calls_cannot_be_paused(self):
        # If this ever regresses, Sudo.sudo stays paused and nothing on the chain
        # can unpause it: the rest of the suite fails and the network needs a reset.
        inner = self.substrate.compose_call('TxPause', 'pause', {'full_name': ('Sudo', 'sudo')})
        receipt = submit(self.substrate, KP_GLOBAL_SUDO, 'Sudo', 'sudo', {'call': inner.value})
        # Sudo.sudo itself succeeds; the inner TxPause.pause fails with Unpausable.
        self.assertEqual(module_error_name(self.substrate, sudo_result(receipt)), 'Unpausable')
        self.assertIsNone(
            self.substrate.query('TxPause', 'PausedCalls', [('Sudo', 'sudo')]).value)

    def test_safe_mode_ends_by_itself(self):
        sudo(self.substrate, 'SafeMode', 'force_enter', {})
        # A real entry lasts 14,400 blocks. Move its end close instead of waiting a day.
        until = best_block(self.substrate) + SAFE_MODE_BLOCKS
        key = self.substrate.create_storage_key('SafeMode', 'EnteredUntil')
        sudo(self.substrate, 'System', 'set_storage', {
            'items': [(key.to_hex(), '0x' + until.to_bytes(4, 'little').hex())],
        })
        self.assertEqual(self.substrate.query('SafeMode', 'EnteredUntil').value, until)
        self._assert_transfer_rejected()

        # It holds through block `until` and ends at the start of the next one.
        wait_until(self.substrate, lambda: best_block(self.substrate) > until + 1,
                   SAFE_MODE_BLOCKS + FINALITY_LAG_BLOCKS)
        self.assertFalse(is_entered(self.substrate))
        events = self.substrate.get_events(self.substrate.get_block_hash(until + 1))
        exits = [e.value['attributes'] for e in events
                 if e.value['module_id'] == 'SafeMode' and e.value['event_id'] == 'Exited']
        self.assertEqual(exits, [{'reason': 'Timeout'}])
        receipt = self._transfer()
        self.assertTrue(receipt.is_success, receipt.error_message)

    def test_transfer_waiting_in_the_pool_does_not_run(self):
        user = self.kp_user.ss58_address
        nonce = self.substrate.get_account_nonce(user)
        # One nonce ahead, so it waits in the pool until something takes `nonce`.
        call = self.substrate.compose_call('Balances', 'transfer_keep_alive', {
            'dest': self.kp_dst.ss58_address,
            'value': TOKEN_NUM_BASE_DEV,
        })
        waiting = self.substrate.create_signed_extrinsic(
            call=call, keypair=self.kp_user, era={'period': 64}, nonce=nonce + 1)
        # author_pendingExtrinsics lists only ready transactions, so it cannot show this one.
        submit_raw(self.substrate, waiting)

        entered = sudo(self.substrate, 'SafeMode', 'force_enter', {})
        # Only on a finalized entry: if a tip reorg dropped it, the transfer would run unpaused.
        entered_at = self.substrate.get_block_number(entered.block_hash)
        wait_until(self.substrate, lambda: finalized_block(self.substrate) >= entered_at,
                   FINALITY_LAG_BLOCKS * 2)
        self.assertTrue(is_entered(self.substrate))
        # System is excepted, so a remark takes `nonce` and the transfer can go next.
        receipt = submit(self.substrate, self.kp_user, 'System', 'remark', {'remark': '0x00'})
        self.assertTrue(receipt.is_success, receipt.error_message)

        remark_at = self.substrate.get_block_number(receipt.block_hash)

        wait_for_n_blocks(self.substrate, 5)
        self.assertTrue(is_entered(self.substrate))
        self.assertEqual(self._free(self.kp_dst), 0)
        # Both happen on this network: a block includes it and the call filter refuses it at
        # dispatch (fee paid, nonce used), or the pool drops it.
        included = self._find_receipt(waiting, remark_at)
        if included:
            self.assertFalse(included.is_success)
            self.assertEqual(included.error_message['name'], 'CallFiltered')
            return

        # Dropped: only the remark used a nonce. Control: the same transfer with the same nonce
        # goes through once safe mode is off, so safe mode held it back, not a lost transaction.
        # A new mortality gives it a new hash; the pool bans the hash of what it dropped.
        self.assertEqual(self.substrate.query('System', 'Account', [user]).value['nonce'], nonce + 1)
        sudo(self.substrate, 'SafeMode', 'force_exit', {})
        retry = self.substrate.create_signed_extrinsic(
            call=call, keypair=self.kp_user, era={'period': 128}, nonce=nonce + 1)
        submit_raw(self.substrate, retry)
        wait_until(self.substrate, lambda: self._free(self.kp_dst) == TOKEN_NUM_BASE_DEV,
                   FINALITY_LAG_BLOCKS)

    def _find_receipt(self, extrinsic, from_block):
        for number in range(from_block, best_block(self.substrate) + 1):
            extrinsics = self.substrate.get_block(self.substrate.get_block_hash(number))['extrinsics']
            for index, candidate in enumerate(extrinsics):
                if candidate.extrinsic_hash == extrinsic.extrinsic_hash:
                    return ExtrinsicReceipt.create_from_extrinsic_identifier(
                        self.substrate, f'{number}-{index}')
        return None

    @unittest.skipUnless(UPGRADE_WASM_PATH, 'set SAFE_MODE_UPGRADE_WASM to run')
    def test_runtime_upgrade_during_safe_mode(self):
        # Leaves the chain on the new spec_version for any test that runs after it.
        spec_before = self.substrate.get_block_runtime_version(
            self.substrate.get_chain_head())['specVersion']
        sudo(self.substrate, 'SafeMode', 'force_enter', {})

        upgrade_runtime(self.substrate, UPGRADE_WASM_PATH)

        substrate = SubstrateInterface(url=WS_URL)
        spec_after = substrate.get_block_runtime_version(
            substrate.get_chain_head())['specVersion']
        self.assertGreater(spec_after, spec_before)
        self.assertTrue(is_entered(substrate))
