import logging
import random
from collections.abc import Callable
from typing import Any
from unittest import mock

from django.test import SimpleTestCase, TestCase

from eth_account import Account
from eth_typing import ChecksumAddress
from hexbytes import HexBytes
from packaging.version import Version

from ...eth import eip712
from ...eth.utils import fast_to_checksum_address, get_empty_tx_params
from ...util.tests.native_test_utils import (
    assert_same_outcome_as_reference,
    build_address_values,
)
from ...util.util import to_0x_hex_str
from .. import safe_tx as safe_tx_module
from ..enums import SafeOperationEnum
from ..exceptions import NotEnoughSafeTransactionGas, SignaturesDataTooShort
from ..multi_send import MultiSendOperation, MultiSendTx
from ..safe_tx import SafeTx
from .safe_test_case import SafeTestCaseMixin

logger = logging.getLogger(__name__)


class TestSafeTx(SafeTestCaseMixin, TestCase):
    def test_multi_send_safe_tx(self):
        owners = [Account.create() for _ in range(2)]
        owner_addresses = [owner.address for owner in owners]
        threshold = 1
        safe = self.deploy_test_safe(
            owners=owner_addresses,
            threshold=threshold,
            initial_funding_wei=self.w3.to_wei(0.1, "ether"),
        )
        safe_contract = safe.contract
        to = self.multi_send_contract.address
        value = 0
        safe_tx_gas = 600000
        base_gas = 200000

        # Atomic swap the owner of a Safe
        new_owner = Account.create()
        owner_to_remove = owners[-1]
        prev_owner = owners[-2]
        owners_expected = [x.address for x in owners[:-1]] + [new_owner.address]
        new_threshold = threshold + 1
        data = HexBytes(
            safe_contract.functions.addOwnerWithThreshold(
                new_owner.address, new_threshold
            ).build_transaction(get_empty_tx_params())["data"]
        )
        data_2 = HexBytes(
            safe_contract.functions.removeOwner(
                prev_owner.address, owner_to_remove.address, new_threshold
            ).build_transaction(get_empty_tx_params())["data"]
        )

        multisend_txs = [
            MultiSendTx(MultiSendOperation.CALL, safe.address, value, d)
            for d in (data, data_2)
        ]
        safe_multisend_data = self.multi_send.build_tx_data(multisend_txs)
        safe_tx = SafeTx(
            self.ethereum_client,
            safe.address,
            to,
            0,
            safe_multisend_data,
            SafeOperationEnum.DELEGATE_CALL.value,
            safe_tx_gas,
            base_gas,
            self.gas_price,
            None,
            None,
            safe_nonce=0,
        )
        safe_tx.sign(owners[0].key)

        self.assertEqual(
            safe_tx.call(tx_sender_address=self.ethereum_test_account.address), 1
        )
        tx_hash, _ = safe_tx.execute(
            tx_sender_private_key=to_0x_hex_str(self.ethereum_test_account.key)
        )
        self.wait_for_receipt(tx_hash)
        self.assertEqual(safe.retrieve_nonce(), 1)
        self.assertEqual(safe.retrieve_threshold(), new_threshold)
        self.assertCountEqual(safe.retrieve_owners(), owners_expected)

    def test_send_safe_tx(self):
        owners = [Account.create() for _ in range(2)]
        owner_addresses = [owner.address for owner in owners]
        threshold = 1
        safe = self.deploy_test_safe(
            owners=owner_addresses,
            threshold=threshold,
            initial_funding_wei=self.w3.to_wei(0.1, "ether"),
        )
        to = Account().create().address
        value = self.w3.to_wei(0.01, "ether")
        safe_tx_gas = 200000
        data_gas = 100000

        safe_tx = SafeTx(
            self.ethereum_client,
            safe.address,
            to,
            value,
            b"",
            0,
            safe_tx_gas,
            data_gas,
            self.gas_price,
            None,
            None,
            safe_nonce=0,
        )

        with self.assertRaises(SignaturesDataTooShort):
            safe_tx.call(tx_sender_address=self.ethereum_test_account.address)

        # Check signing
        self.assertFalse(safe_tx.signers)
        safe_tx.sign(owners[0].key)
        self.assertIn(owners[0].address, safe_tx.signers)

        with self.assertRaises(NotEnoughSafeTransactionGas):
            safe_tx.call(
                tx_sender_address=self.ethereum_test_account.address,
                tx_gas=safe_tx_gas // 2,
            )

        self.assertEqual(
            safe_tx.call(tx_sender_address=self.ethereum_test_account.address), 1
        )
        tx_hash, _ = safe_tx.execute(
            tx_sender_private_key=self.ethereum_test_account.key
        )
        self.wait_for_receipt(tx_hash)
        self.assertEqual(self.ethereum_client.get_balance(to), value)

        safe_tx.unsign(owners[0].address)
        self.assertFalse(safe_tx.signers)

    def test_sign_safe_tx(self):
        owners = [Account.create() for _ in range(3)]
        owners_unsorted = sorted(owners, key=lambda x: int(x.address, 16), reverse=True)
        owner_addresses = [owner.address for owner in owners_unsorted]
        threshold = 1
        safe = self.deploy_test_safe(
            owners=owner_addresses,
            threshold=threshold,
            initial_funding_wei=self.w3.to_wei(0.1, "ether"),
        )
        to = Account().create().address
        value = self.w3.to_wei(0.01, "ether")

        safe_tx = SafeTx(
            self.ethereum_client,
            safe.address,
            to,
            value,
            b"",
            0,
            200000,
            100000,
            self.gas_price,
            None,
            None,
            safe_nonce=0,
        )

        safe_tx.sign(owners_unsorted[0].key)
        safe_tx.sign(owners_unsorted[2].key)
        signers = [owner_addresses[0], owner_addresses[2]]

        self.assertEqual(safe_tx.signers, safe_tx.sorted_signers)
        self.assertNotEqual(signers, safe_tx.signers)
        self.assertEqual(set(signers), set(safe_tx.signers))
        self.assertEqual(len(safe_tx.signers), 2)

        safe_tx.sign(owners_unsorted[1].key)
        signers = owner_addresses
        self.assertEqual(safe_tx.signers, safe_tx.sorted_signers)
        self.assertNotEqual(signers, safe_tx.signers)
        self.assertEqual(set(signers), set(safe_tx.signers))
        self.assertEqual(len(safe_tx.signers), 3)

        # Sign again
        safe_tx.sign(owners_unsorted[0].key)
        self.assertEqual(len(safe_tx.signers), 3)

        # Sign again
        safe_tx.unsign(owners_unsorted[1].address)
        signers = [owner_addresses[0], owner_addresses[2]]
        self.assertEqual(set(signers), set(safe_tx.signers))
        self.assertEqual(len(safe_tx.signers), 2)

    def test_unsign_safe_tx(self):
        owners = [Account.create() for _ in range(3)]
        owners_unsorted = sorted(owners, key=lambda x: int(x.address, 16), reverse=True)
        owner_addresses = [owner.address for owner in owners_unsorted]
        threshold = 1
        safe = self.deploy_test_safe(
            owners=owner_addresses,
            threshold=threshold,
            initial_funding_wei=self.w3.to_wei(0.1, "ether"),
        )
        to = Account().create().address
        value = self.w3.to_wei(0.01, "ether")

        safe_tx = SafeTx(
            self.ethereum_client,
            safe.address,
            to,
            value,
            b"",
            0,
            200000,
            100000,
            self.gas_price,
            None,
            None,
            safe_nonce=0,
        )

        safe_tx.sign(owners_unsorted[0].key)
        safe_tx.sign(owners_unsorted[1].key)
        safe_tx.sign(owners_unsorted[2].key)
        signers = [owner_addresses[0], owner_addresses[1], owner_addresses[2]]

        self.assertEqual(safe_tx.signers, safe_tx.sorted_signers)
        self.assertEqual(set(signers), set(safe_tx.signers))
        self.assertEqual(len(safe_tx.signers), 3)

        # test unsign
        signature_1_removed = safe_tx.unsign(owners_unsorted[1].address)
        self.assertTrue(signature_1_removed)
        signers = [owner_addresses[0], owner_addresses[2]]
        self.assertEqual(set(signers), set(safe_tx.signers))
        self.assertEqual(len(safe_tx.signers), 2)

        signature_2_removed = safe_tx.unsign(owners_unsorted[2].address)
        self.assertTrue(signature_2_removed)
        signers = [owner_addresses[0]]
        self.assertEqual(set(signers), set(safe_tx.signers))
        self.assertEqual(len(safe_tx.signers), 1)

        signature_0_removed = safe_tx.unsign(owners_unsorted[0].address)
        self.assertTrue(signature_0_removed)
        self.assertEqual(set(), set(safe_tx.signers))
        self.assertEqual(len(safe_tx.signers), 0)

        # test unsign with invalid address
        safe_tx.sign(owners_unsorted[0].key)
        signers = [owner_addresses[0]]
        self.assertEqual(set(signers), set(safe_tx.signers))
        self.assertEqual(len(safe_tx.signers), 1)

        signature_removed = safe_tx.unsign(Account.create().address)
        self.assertFalse(signature_removed)
        self.assertEqual(set(signers), set(safe_tx.signers))
        self.assertEqual(len(safe_tx.signers), 1)

    def test_hash_safe_multisig_tx(self):
        # -------- Old version of the contract --------------------------
        expected_hash = HexBytes(
            "0xc9d69a2350aede7978fdee58e702647e4bbdc82168577aa4a43b66ad815c6d1a"
        )
        tx_hash = SafeTx(
            self.ethereum_client,
            "0x692a70d2e424a56d2c6c27aa97d1a86395877b3a",
            "0x5AC255889882aaB35A2aa939679E3F3d4Cea221E",
            5000000,
            HexBytes("0x00"),
            0,
            50000,
            100,
            10000,
            "0x" + "0" * 40,
            "0x" + "0" * 40,
            safe_nonce=67,
            safe_version="0.1.0",
        ).safe_tx_hash
        self.assertEqual(expected_hash, tx_hash)

        expected_hash = HexBytes(
            "0x8ca8db91d72b379193f6e229eb2dff0d0621b6ef452d90638ee3206e9b7349b3"
        )
        tx_hash = SafeTx(
            self.ethereum_client,
            "0x692a70d2e424a56d2c6c27aa97d1a86395877b3a",
            "0x" + "0" * 40,
            80000000,
            HexBytes("0x562944"),
            2,
            54522,
            773,
            22000000,
            "0x" + "0" * 40,
            "0x" + "0" * 40,
            safe_nonce=257000,
            safe_version="0.1.0",
        ).safe_tx_hash
        self.assertEqual(expected_hash, tx_hash)

        # -------- New version of the contract --------------------------
        expected_hash = HexBytes(
            "0x7c60341f3e1b4483575f38e84e97d6b332a2dd55b9290f39e6e26eef29a04fe7"
        )
        tx_hash = SafeTx(
            self.ethereum_client,
            "0x692a70D2e424a56D2C6C27aA97D1a86395877b3A",
            "0x5AC255889882aaB35A2aa939679E3F3d4Cea221E",
            5000000,
            HexBytes("0x00"),
            0,
            50000,
            100,
            10000,
            "0x" + "0" * 40,
            "0x" + "0" * 40,
            safe_nonce=67,
            safe_version="1.0.0",
        ).safe_tx_hash
        self.assertEqual(expected_hash, tx_hash)

        expected_hash = HexBytes(
            "0xf585279fd867c94738096f4eab964e9e202014d2f0d5155d751099ad85cbe504"
        )
        tx_hash = SafeTx(
            self.ethereum_client,
            "0x692a70D2e424a56D2C6C27aA97D1a86395877b3A",
            "0x" + "0" * 40,
            80000000,
            HexBytes("0x562944"),
            2,
            54522,
            773,
            22000000,
            "0x" + "0" * 40,
            "0x" + "0" * 40,
            safe_nonce=257000,
            safe_version="1.0.0",
        ).safe_tx_hash
        self.assertEqual(expected_hash, tx_hash)

        safe = self.deploy_test_safe_v1_1_1()
        # Expected hash must be the same calculated by `getTransactionHash` of the contract
        expected_hash = safe.contract.functions.getTransactionHash(
            "0x5AC255889882aaB35A2aa939679E3F3d4Cea221E",
            5212459,
            HexBytes(0x00),
            1,
            123456,
            122,
            12345,
            "0x" + "2" * 40,
            "0x" + "2" * 40,
            10789,
        ).call()
        safe_tx_hash = SafeTx(
            self.ethereum_client,
            safe.address,
            "0x5AC255889882aaB35A2aa939679E3F3d4Cea221E",
            5212459,
            HexBytes(0x00),
            1,
            123456,
            122,
            12345,
            "0x" + "2" * 40,
            "0x" + "2" * 40,
            safe_nonce=10789,
            safe_version="1.0.0",
        ).safe_tx_hash
        self.assertEqual(HexBytes(expected_hash), safe_tx_hash)

        # Safe v1.3.0
        safe = self.deploy_test_safe()
        # Expected hash must be the same calculated by `getTransactionHash` of the contract
        expected_hash = safe.contract.functions.getTransactionHash(
            "0x5AC255889882aaB35A2aa939679E3F3d4Cea221E",
            5212459,
            HexBytes(0x00),
            1,
            123456,
            122,
            12345,
            "0x" + "2" * 40,
            "0x" + "2" * 40,
            10789,
        ).call()
        safe_tx_hash = SafeTx(
            self.ethereum_client,
            safe.address,
            "0x5AC255889882aaB35A2aa939679E3F3d4Cea221E",
            5212459,
            HexBytes(0x00),
            1,
            123456,
            122,
            12345,
            "0x" + "2" * 40,
            "0x" + "2" * 40,
            safe_nonce=10789,
            safe_version="1.3.0",
        ).safe_tx_hash
        self.assertEqual(HexBytes(expected_hash), safe_tx_hash)

    def test_hash_safe_multisig_tx_1_3(self):
        safe_address = "0x2B0b9cBDA3D7b0F760187c52A8FFB18C48E5d96A"
        expected_hash = (
            "0x01d42a801ac44d3ebd43592be980dea0756d7f7b27d718d3016a42ea7ce85587"
        )
        to = "0x79613FD49472C3C7a32188e45ff00e7bdC8a897d"
        data = HexBytes("0x1212")
        value = 2
        operation = 0
        safe_tx_gas = 0
        base_gas = 0
        gas_price = 0
        gas_token = "0xFA995c7a0d32A4e7497508a5C380369BE8dB49Db"
        refund_receiver = "0x6b92f5E5360bfCa8F5d3FcE65D87382967847983"
        safe_nonce = 17
        chain_id = 4  # Rinkeby
        safe_tx_hash = SafeTx(
            self.ethereum_client,
            safe_address,
            to,
            value,
            data,
            operation,
            safe_tx_gas,
            base_gas,
            gas_price,
            gas_token,
            refund_receiver,
            safe_nonce=safe_nonce,
            safe_version="1.3.0",
            chain_id=chain_id,
        ).safe_tx_hash
        self.assertEqual(HexBytes(expected_hash), safe_tx_hash)

        # Check against `getTransactionHash` of the Safe v1.5.0 singleton deployed on
        # the test node. The Safe tx hash is the same for v1.3.0 and newer
        chain_id = self.ethereum_client.w3.eth.chain_id
        safe_tx_hash = SafeTx(
            self.ethereum_client,
            self.safe_contract.address,
            to,
            value,
            data,
            operation,
            safe_tx_gas,
            base_gas,
            gas_price,
            gas_token,
            refund_receiver,
            safe_nonce=safe_nonce,
            safe_version="1.3.0",
            chain_id=chain_id,
        ).safe_tx_hash
        expected_hash = self.safe_contract.functions.getTransactionHash(
            to,
            value,
            data,
            operation,
            safe_tx_gas,
            base_gas,
            gas_price,
            gas_token,
            refund_receiver,
            safe_nonce,
        ).call()
        self.assertEqual(HexBytes(expected_hash), safe_tx_hash)


SAFE_VERSIONS = (
    "0.0.1",
    "0.1.0",
    "1.0.0",
    "1.1.1",
    "1.2.0",
    "1.3.0",
    "1.3.0+L2",
    "1.4.1",
    "1.4.1+L2",
    "1.5.0",
    "1.5.0+L2",
)


def build_safe_tx(
    random_generator: random.Random, safe_version: str = "1.4.1"
) -> SafeTx:
    def random_address() -> ChecksumAddress:
        return fast_to_checksum_address(random_generator.randbytes(20))

    return SafeTx(
        None,  # type: ignore[arg-type]
        random_address(),
        random_address(),
        random_generator.getrandbits(96),
        random_generator.randbytes(68),
        1,
        50000,
        21000,
        random_generator.getrandbits(64),
        random_address(),
        random_address(),
        safe_nonce=random_generator.getrandbits(32),
        safe_version=safe_version,
        chain_id=11155111,
    )


def build_reference_eip712_structured_data(safe_tx: SafeTx) -> dict[str, Any]:
    """
    Build the EIP-712 typed data of the Safe transaction.

    It is written out on its own so the tests do not share the type definitions of
    `SafeTx`.
    """
    safe_version = Version(safe_tx.safe_version)
    base_gas_key = "baseGas" if safe_version >= Version("1.0.0") else "dataGas"
    types: dict[str, list[dict[str, str]]] = {
        "EIP712Domain": [{"name": "verifyingContract", "type": "address"}],
        "SafeTx": [
            {"name": "to", "type": "address"},
            {"name": "value", "type": "uint256"},
            {"name": "data", "type": "bytes"},
            {"name": "operation", "type": "uint8"},
            {"name": "safeTxGas", "type": "uint256"},
            {"name": base_gas_key, "type": "uint256"},
            {"name": "gasPrice", "type": "uint256"},
            {"name": "gasToken", "type": "address"},
            {"name": "refundReceiver", "type": "address"},
            {"name": "nonce", "type": "uint256"},
        ],
    }
    message = {
        "to": safe_tx.to,
        "value": safe_tx.value,
        "data": safe_tx.data,
        "operation": safe_tx.operation,
        "safeTxGas": safe_tx.safe_tx_gas,
        base_gas_key: safe_tx.base_gas,
        "gasPrice": safe_tx.gas_price,
        "gasToken": safe_tx.gas_token,
        "refundReceiver": safe_tx.refund_receiver,
        "nonce": safe_tx.safe_nonce,
    }
    domain: dict[str, Any] = {"verifyingContract": safe_tx.safe_address}
    if safe_version >= Version("1.3.0"):
        domain["chainId"] = safe_tx.chain_id
        types["EIP712Domain"].insert(0, {"name": "chainId", "type": "uint256"})
    return {
        "types": types,
        "primaryType": "SafeTx",
        "domain": domain,
        "message": message,
    }


def build_node_lookup(
    node_lookups: list[str], name: str, value: Any
) -> Callable[[], Any]:
    """
    Build a node lookup that records its call.

    :return: function that adds ``name`` to ``node_lookups`` and returns ``value``
    """

    def node_lookup() -> Any:
        node_lookups.append(name)
        return value

    return node_lookup


def get_safe_tx_hash_preimage(safe_tx: SafeTx) -> HexBytes:
    return safe_tx.safe_tx_hash_preimage


def get_safe_tx_hash_preimage_with_eip712_encoder(safe_tx: SafeTx) -> HexBytes:
    return HexBytes(
        b"".join(eip712.eip712_encode(build_reference_eip712_structured_data(safe_tx)))
    )


class TestSafeTxHashSameAsEip712Encoder(SimpleTestCase):
    """The fast `safe_tx_hash_preimage` gives the result or error of the EIP-712 encoder."""

    def setUp(self) -> None:
        # The seed is in the subtest of each failure, to run the same values again
        self.seed = random.randrange(2**32)
        self.random_generator = random.Random(self.seed)

    def assert_same_preimage_as_eip712_encoder(self, safe_tx: SafeTx) -> None:
        assert_same_outcome_as_reference(
            self,
            get_safe_tx_hash_preimage,
            get_safe_tx_hash_preimage_with_eip712_encoder,
            safe_tx,
        )

    def test_eip712_structured_data(self) -> None:
        """`eip712_structured_data` gives the same typed data as the reference."""
        for safe_version in SAFE_VERSIONS:
            safe_tx = build_safe_tx(self.random_generator, safe_version)
            expected_structured_data = build_reference_eip712_structured_data(safe_tx)
            expected_structured_data["message"]["dataGas"] = safe_tx.base_gas
            with self.subTest(safe_version=safe_version, seed=self.seed):
                self.assertEqual(
                    safe_tx.eip712_structured_data, expected_structured_data
                )

    def test_random_safe_txs(self) -> None:
        """Random transactions of every Safe version, also with checksummed, lowercase and uppercase addresses."""
        for safe_version in SAFE_VERSIONS:
            for _ in range(10):
                safe_tx = build_safe_tx(self.random_generator, safe_version)
                with self.subTest(safe_version=safe_version, seed=self.seed):
                    self.assert_same_preimage_as_eip712_encoder(safe_tx)
                    safe_tx.to = safe_tx.to.lower()  # type: ignore[assignment]
                    safe_tx.gas_token = "0x" + safe_tx.gas_token[2:].upper()  # type: ignore[assignment]
                    self.assert_same_preimage_as_eip712_encoder(safe_tx)

    def test_edge_values(self) -> None:
        """Values at the edge of their type, and values the fast path leaves to the EIP-712 encoder."""
        address_values = build_address_values(
            self.random_generator.randbytes(20), self.random_generator
        ) + [
            "0x" + "0" * 40,
            "0x" + "1234567890" * 4,
            fast_to_checksum_address("0x" + "abcdef" * 6 + "abcd"),
            "0x" + "abcdef" * 6 + "abcd",
            fast_to_checksum_address("0x" + "0" * 39 + "a"),
        ]
        uint256_values: list[Any] = [
            0,
            1,
            2**256 - 1,
            2**256,
            -1,
            True,
            "5",
            "0x05",
            5.0,
            None,
        ]
        values_by_field: dict[str, list[Any]] = {
            "safe_address": address_values,
            "to": address_values,
            "gas_token": address_values,
            "refund_receiver": address_values,
            "value": uint256_values,
            "safe_tx_gas": uint256_values,
            "base_gas": uint256_values,
            "gas_price": uint256_values,
            "safe_nonce": uint256_values,
            "chain_id": uint256_values,
            "operation": [0, 1, 2, 255, 256, -1, True, "1", 1.0, None],
            "data": [
                b"",
                self.random_generator.randbytes(1),
                self.random_generator.randbytes(10_000),
                HexBytes("0x1234"),
                "0x1234",
                "1234",
                bytearray(b"1234"),
                memoryview(b"1234"),
                None,
                1234,
            ],
        }
        for field, values in values_by_field.items():
            for value in values:
                for safe_version in ("1.0.0", "1.4.1"):
                    safe_tx = build_safe_tx(self.random_generator, safe_version)
                    setattr(safe_tx, field, value)
                    with self.subTest(
                        field=field,
                        value=value,
                        safe_version=safe_version,
                        seed=self.seed,
                    ):
                        self.assert_same_preimage_as_eip712_encoder(safe_tx)

    def test_safe_versions(self) -> None:
        """Short, pre-release, invalid and not `str` versions give the same result or error."""
        for safe_version in ("1.3", "1.3.0-rc", "latest", "", None, ["1.3.0"]):
            with self.subTest(safe_version=safe_version, seed=self.seed):
                self.assert_same_preimage_as_eip712_encoder(
                    build_safe_tx(self.random_generator, safe_version)  # type: ignore[arg-type]
                )

    def test_node_lookup_order(self) -> None:
        """
        Without them, the version, the nonce and the chain id are read from the node.

        They are read in that order, with the direct encoding and with the EIP-712
        encoder.
        """
        for data in (b"1234", "0x1234"):
            node_lookups: list[str] = []
            ethereum_client = mock.MagicMock()
            ethereum_client.get_chain_id.side_effect = build_node_lookup(
                node_lookups, "chain_id", 1
            )
            safe_contract = mock.MagicMock()
            safe_contract.functions.VERSION.return_value.call.side_effect = (
                build_node_lookup(node_lookups, "safe_version", "1.4.1")
            )
            safe_contract.functions.nonce.return_value.call.side_effect = (
                build_node_lookup(node_lookups, "safe_nonce", 5)
            )
            safe_tx = build_safe_tx(self.random_generator)
            safe_tx.ethereum_client = ethereum_client
            safe_tx._safe_version = safe_tx._safe_nonce = safe_tx._chain_id = None
            safe_tx.data = data  # type: ignore[assignment]
            with (
                self.subTest(data=data),
                mock.patch.object(
                    SafeTx, "contract", new_callable=mock.PropertyMock
                ) as contract,
            ):
                contract.return_value = safe_contract
                self.assertEqual(len(safe_tx.safe_tx_hash), 32)
                self.assertEqual(
                    node_lookups, ["safe_version", "safe_nonce", "chain_id"]
                )

    def test_subclass_eip712_structured_data(self) -> None:
        """A subclass that overrides `eip712_structured_data` gets the hash of its typed data."""

        class SafeTxWithOtherDomain(SafeTx):
            @property
            def eip712_structured_data(self) -> dict[str, Any]:
                structured_data = super().eip712_structured_data
                structured_data["domain"]["verifyingContract"] = "0x" + "1" * 40
                return structured_data

        safe_tx = build_safe_tx(self.random_generator)
        safe_tx_with_other_domain = SafeTxWithOtherDomain(
            None,  # type: ignore[arg-type]
            safe_tx.safe_address,
            safe_tx.to,
            safe_tx.value,
            safe_tx.data,
            safe_tx.operation,
            safe_tx.safe_tx_gas,
            safe_tx.base_gas,
            safe_tx.gas_price,
            safe_tx.gas_token,
            safe_tx.refund_receiver,
            safe_nonce=safe_tx.safe_nonce,
            safe_version=safe_tx.safe_version,
            chain_id=safe_tx.chain_id,
        )
        self.assertEqual(
            safe_tx_with_other_domain.safe_tx_hash_preimage,
            HexBytes(
                b"".join(
                    eip712.eip712_encode(
                        safe_tx_with_other_domain.eip712_structured_data
                    )
                )
            ),
        )
        self.assertNotEqual(
            safe_tx_with_other_domain.safe_tx_hash, safe_tx.safe_tx_hash
        )

    def test_subclass_eip712_structured_data_without_safe_lookups(self) -> None:
        """
        Hash a subclass whose typed data does not use the Safe version or nonce.

        It gets its hash with no version, nonce or Ethereum client.
        """
        typed_data = build_reference_eip712_structured_data(
            build_safe_tx(self.random_generator)
        )

        class SafeTxWithOwnTypedData(SafeTx):
            @property
            def eip712_structured_data(self) -> dict[str, Any]:
                return typed_data

        safe_tx = build_safe_tx(self.random_generator)
        safe_tx_with_own_typed_data = SafeTxWithOwnTypedData(
            None,  # type: ignore[arg-type]
            safe_tx.safe_address,
            safe_tx.to,
            safe_tx.value,
            safe_tx.data,
            safe_tx.operation,
            safe_tx.safe_tx_gas,
            safe_tx.base_gas,
            safe_tx.gas_price,
            safe_tx.gas_token,
            safe_tx.refund_receiver,
        )
        self.assertEqual(
            safe_tx_with_own_typed_data.safe_tx_hash,
            HexBytes(eip712.eip712_encode_hash(typed_data)),
        )

    def test_replaced_eip712_structured_data(self) -> None:
        """An `eip712_structured_data` replaced on `SafeTx` is used for the hash."""
        typed_data = build_reference_eip712_structured_data(
            build_safe_tx(self.random_generator)
        )
        safe_tx = build_safe_tx(self.random_generator)
        with mock.patch.object(
            SafeTx, "eip712_structured_data", property(lambda _: typed_data)
        ):
            self.assertEqual(
                safe_tx.safe_tx_hash, HexBytes(eip712.eip712_encode_hash(typed_data))
            )

    def test_eip712_encoder_is_only_used_for_other_values(self) -> None:
        """Common values do not use the EIP-712 encoder, other values do."""
        safe_tx = build_safe_tx(self.random_generator)
        with mock.patch.object(
            safe_tx_module, "eip712_encode", wraps=eip712.eip712_encode
        ) as eip712_encode:
            self.assertEqual(len(safe_tx.safe_tx_hash), 32)
            eip712_encode.assert_not_called()
            safe_tx.data = "0x1234"  # type: ignore[assignment]
            self.assertEqual(len(safe_tx.safe_tx_hash), 32)
            eip712_encode.assert_called_once()
