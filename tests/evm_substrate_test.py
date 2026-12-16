import pytest

from substrateinterface import SubstrateInterface, Keypair
from tools.constants import WS_URL, KP_GLOBAL_SUDO
from peaq.eth import calculate_evm_account, calculate_evm_addr
from peaq.utils import ExtrinsicBatch
from peaq.sudo_extrinsic import funds
from tools.peaq_eth_utils import get_eth_balance
import unittest

import pprint
pp = pprint.PrettyPrinter(indent=4)

GAS_LIMIT = 4294967
TOKEN_NUM = 100 * (10 ** 18)
ETH_DST_ADDR = '0x8eaf04151687736326c9fea17e25fc5287613693'
ERC20_BYTECODE_FILE = 'ETH/erc20/bytecode'


def get_byte_code_from_file(file):
    with open(file, 'r') as f:
        bytecode = f.readline()
    return bytecode


# For the ERC 20 token
# https://github.com/paritytech/frontier/blob/master/template/examples/contract-erc20/truffle/contracts/MyToken.json#L259
def create_constract(substrate, kp_src, eth_src, erc20_bytecode):
    batch = ExtrinsicBatch(substrate, kp_src)
    batch.compose_call(
        'EVM',
        'create',
        {
            'source': eth_src,
            'init': erc20_bytecode,
            'value': int('0x0', 16),
            'gas_limit': 4294967,
            'max_fee_per_gas': 21000 * 10 ** 9,
            'max_priority_fee_per_gas': 2 * 10 ** 9,
            'nonce': None,
            'access_list': []
        }
    )
    return batch.execute()


def call_eth_transfer(substrate, kp_src, eth_src, eth_dst):
    batch = ExtrinsicBatch(substrate, kp_src)
    batch.compose_call(
        'EVM',
        'call',
        {
            'source': eth_src,
            'target': eth_dst,
            'input': '0x',
            'value': int('0xffff', 16),
            'gas_limit': GAS_LIMIT,
            'max_fee_per_gas': 21000 * 10 ** 9,
            'max_priority_fee_per_gas': 2 * 10 ** 9,
            'nonce': None,
            'access_list': []
        }
    )
    return batch.execute()


# The runtime refuses EVM.call, EVM.create and EVM.create2 from signed origins: they run
# without the proof size limit that Ethereum.transact applies. EVM transactions go through
# Ethereum.transact instead.
@pytest.mark.eth
@pytest.mark.substrate
class TestEVMSubstrateExtrinsic(unittest.TestCase):
    def setUp(self):
        self._conn = SubstrateInterface(url=WS_URL)
        self._kp_src = Keypair.create_from_uri('//Alice')
        self._eth_src = calculate_evm_addr(self._kp_src.ss58_address)
        self._eth_deposited_src = calculate_evm_account(self._eth_src)

    def assert_call_filtered(self, receipt):
        self.assertFalse(receipt.is_success, 'a signed EVM extrinsic should be refused')
        self.assertEqual(receipt.error_message['name'], 'CallFiltered', f'{receipt.error_message}')

    def test_evm_substrate_transfer_is_filtered(self):
        conn = self._conn
        kp_src = self._kp_src
        eth_src = self._eth_src

        # Setup: fund the source so the filter is the only reason to fail
        funds(conn, KP_GLOBAL_SUDO, [self._eth_deposited_src], TOKEN_NUM)
        self.assertNotEqual(get_eth_balance(conn, eth_src), 0)
        eth_before_balance = get_eth_balance(conn, ETH_DST_ADDR)

        # Execute
        receipt = call_eth_transfer(conn, kp_src, eth_src, ETH_DST_ADDR)

        # Check
        self.assert_call_filtered(receipt)
        self.assertEqual(get_eth_balance(conn, ETH_DST_ADDR), eth_before_balance)

    def test_evm_substrate_create_is_filtered(self):
        conn = self._conn
        kp_src = self._kp_src
        eth_src = self._eth_src

        # Setup: fund the source so the filter is the only reason to fail
        funds(conn, KP_GLOBAL_SUDO, [self._eth_deposited_src], TOKEN_NUM)
        erc20_byte_code = get_byte_code_from_file(ERC20_BYTECODE_FILE)

        # Execute
        receipt = create_constract(conn, kp_src, eth_src, erc20_byte_code)

        # Check
        self.assert_call_filtered(receipt)
