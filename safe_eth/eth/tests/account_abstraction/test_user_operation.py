import copy
from unittest import TestCase

from eth_abi import encode as abi_encode
from hexbytes import HexBytes

from safe_eth.eth.utils import fast_keccak
from safe_eth.util.util import to_0x_hex_str

from ...account_abstraction import UserOperation
from ...account_abstraction.user_operation import UserOperationV07
from ..mocks.mock_bundler import (
    safe_4337_chain_id_mock,
    safe_4337_user_operation_hash_mock,
    user_operation_mock,
    user_operation_v07_hash_1,
    user_operation_v07_hash_2,
    user_operation_v07_hash_v150,
    user_operation_v07_mock_1,
    user_operation_v07_mock_2,
    user_operation_v07_mock_v150,
)


class TestUserOperation(TestCase):
    def test_calculate_user_operation_hash_V06(self):
        user_operation_hash = safe_4337_user_operation_hash_mock
        user_operation = UserOperation.from_bundler_response(
            to_0x_hex_str(user_operation_hash), user_operation_mock["result"]
        )
        self.assertIsInstance(user_operation, UserOperation)
        self.assertEqual(
            user_operation.calculate_user_operation_hash(safe_4337_chain_id_mock),
            user_operation_hash,
        )

    def test_calculate_user_operation_hash_V07(self):
        for (
            user_operation_v07_hash,
            user_operation_v07_mock,
            user_operation_v07_chain_id,
        ) in [
            (
                user_operation_v07_hash_1,
                user_operation_v07_mock_1,
                safe_4337_chain_id_mock,
            ),
            (
                user_operation_v07_hash_2,
                user_operation_v07_mock_2,
                safe_4337_chain_id_mock,
            ),
            (
                user_operation_v07_hash_v150,
                user_operation_v07_mock_v150,
                safe_4337_chain_id_mock,
            ),
        ]:
            user_operation_hash = user_operation_v07_hash
            user_operation = UserOperation.from_bundler_response(
                to_0x_hex_str(user_operation_hash), user_operation_v07_mock["result"]
            )
            self.assertIsInstance(user_operation, UserOperationV07)
            self.assertEqual(
                user_operation.calculate_user_operation_hash(
                    user_operation_v07_chain_id
                ),
                user_operation_hash,
            )

    def test_paymaster_and_data_zero_gas_limit_and_empty_data(self):
        base = UserOperation.from_bundler_response(
            to_0x_hex_str(user_operation_v07_hash_2),
            user_operation_v07_mock_2["result"],
        )
        self.assertIsInstance(base, UserOperationV07)
        assert isinstance(base, UserOperationV07)
        assert base.paymaster is not None

        # Valid v0.7 UserOperation with paymasterPostOpGasLimit == 0
        op_zero_post_op = UserOperationV07(
            user_operation_hash=base.user_operation_hash,
            sender=base.sender,
            nonce=base.nonce,
            call_data=base.call_data,
            call_gas_limit=base.call_gas_limit,
            verification_gas_limit=base.verification_gas_limit,
            pre_verification_gas=base.pre_verification_gas,
            max_fee_per_gas=base.max_fee_per_gas,
            max_priority_fee_per_gas=base.max_priority_fee_per_gas,
            signature=base.signature,
            entry_point=base.entry_point,
            paymaster=base.paymaster,
            paymaster_verification_gas_limit=35470,
            paymaster_post_op_gas_limit=0,
            paymaster_data=b"\x01\x02",
        )
        expected_paymaster_and_data = (
            HexBytes(base.paymaster).rjust(20, b"\x00")
            + (35470).to_bytes(16, "big")
            + (0).to_bytes(16, "big")
            + b"\x01\x02"
        )
        self.assertEqual(
            op_zero_post_op.paymaster_and_data, expected_paymaster_and_data
        )

        # Verify ERC-4337 v0.7 userOpHash incorporates the non-empty paymaster_and_data
        packed = abi_encode(
            [
                "address",
                "uint256",
                "bytes32",
                "bytes32",
                "bytes32",
                "uint256",
                "bytes32",
                "bytes32",
            ],
            [
                op_zero_post_op.sender,
                op_zero_post_op.nonce,
                fast_keccak(op_zero_post_op.init_code),
                fast_keccak(op_zero_post_op.call_data),
                op_zero_post_op.account_gas_limits,
                op_zero_post_op.pre_verification_gas,
                op_zero_post_op.gas_fees,
                fast_keccak(expected_paymaster_and_data),
            ],
        )
        expected_hash = fast_keccak(
            abi_encode(
                ["bytes32", "address", "uint256"],
                [
                    fast_keccak(packed),
                    op_zero_post_op.entry_point,
                    safe_4337_chain_id_mock,
                ],
            )
        )
        self.assertEqual(
            op_zero_post_op.calculate_user_operation_hash(safe_4337_chain_id_mock),
            expected_hash,
        )

        # Valid v0.7 UserOperation with empty paymaster_data (b"") and 0 postOp gas
        op_empty_data = UserOperationV07(
            user_operation_hash=base.user_operation_hash,
            sender=base.sender,
            nonce=base.nonce,
            call_data=base.call_data,
            call_gas_limit=base.call_gas_limit,
            verification_gas_limit=base.verification_gas_limit,
            pre_verification_gas=base.pre_verification_gas,
            max_fee_per_gas=base.max_fee_per_gas,
            max_priority_fee_per_gas=base.max_priority_fee_per_gas,
            signature=base.signature,
            entry_point=base.entry_point,
            paymaster=base.paymaster,
            paymaster_verification_gas_limit=35470,
            paymaster_post_op_gas_limit=0,
            paymaster_data=b"",
        )
        self.assertEqual(
            op_empty_data.paymaster_and_data,
            HexBytes(base.paymaster).rjust(20, b"\x00")
            + (35470).to_bytes(16, "big")
            + (0).to_bytes(16, "big"),
        )

        # Missing paymaster must still yield b""
        op_no_paymaster = UserOperationV07(
            user_operation_hash=base.user_operation_hash,
            sender=base.sender,
            nonce=base.nonce,
            call_data=base.call_data,
            call_gas_limit=base.call_gas_limit,
            verification_gas_limit=base.verification_gas_limit,
            pre_verification_gas=base.pre_verification_gas,
            max_fee_per_gas=base.max_fee_per_gas,
            max_priority_fee_per_gas=base.max_priority_fee_per_gas,
            signature=base.signature,
            entry_point=base.entry_point,
        )
        self.assertEqual(op_no_paymaster.paymaster_and_data, b"")

    def test_from_bundler_response_v07_null_factory_and_zero_paymaster_fields(self):
        response = copy.deepcopy(user_operation_v07_mock_2["result"])
        response["userOperation"]["factory"] = None
        response["userOperation"]["factoryData"] = None
        response["userOperation"]["paymasterPostOpGasLimit"] = "0x0"
        response["userOperation"]["paymasterData"] = "0x"

        user_op = UserOperation.from_bundler_response(
            to_0x_hex_str(user_operation_v07_hash_2), response
        )
        self.assertIsInstance(user_op, UserOperationV07)
        assert isinstance(user_op, UserOperationV07)
        self.assertIsNone(user_op.factory)
        self.assertIsNone(user_op.factory_data)
        self.assertEqual(user_op.paymaster_post_op_gas_limit, 0)
        self.assertEqual(user_op.paymaster_data, b"")
        self.assertEqual(len(user_op.paymaster_and_data), 52)
