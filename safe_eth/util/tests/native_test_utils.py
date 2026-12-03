import array
import random
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from unittest import TestCase, mock

from Crypto.Hash import keccak as pycryptodome_keccak
from eth_hash.auto import keccak as eth_hash_keccak
from eth_utils import to_checksum_address
from hexbytes import HexBytes

from safe_eth.util import native


@contextmanager
def eth_hash_backend() -> Iterator[None]:
    """
    Make eth-hash use its own backend instead of the native keccak256.

    This also applies to web3, eth-utils and eth-keys, which use eth-hash.
    """
    with (
        mock.patch.object(eth_hash_keccak, "hasher", native.eth_hash_backend_hasher),
        mock.patch.object(
            eth_hash_keccak, "preimage", native.eth_hash_backend_preimage
        ),
    ):
        yield


def reference_keccak256(data: bytes) -> bytes:
    """keccak256 of the raw bytes of ``data``, with pycryptodome."""
    return pycryptodome_keccak.new(
        digest_bits=256, data=memoryview(data).tobytes()
    ).digest()


def call_outcome(function: Callable[..., Any], *args: Any) -> tuple[Any, ...]:
    """
    Call ``function(*args)`` and return its result or its error.

    :return: ``("result", <result>, <result type>)`` or
        ``("error", <exception type>, <exception message>)``
    """
    try:
        result = function(*args)
    except Exception as error:  # noqa: BLE001
        return ("error", type(error), str(error))
    return ("result", result, type(result))


def assert_same_outcome_as_reference(
    test_case: TestCase,
    function: Callable[..., Any],
    reference_function: Callable[..., Any],
    *args: Any,
) -> None:
    """
    Check ``function(*args)`` has the same outcome as ``reference_function(*args)``.

    It returns the same value, or raises the same error with the same message.
    ``reference_function`` runs with the eth-hash backend instead of the native
    keccak256.
    """
    outcome = call_outcome(function, *args)
    with eth_hash_backend():
        reference_outcome = call_outcome(reference_function, *args)
    test_case.assertEqual(outcome, reference_outcome, (function.__name__, args))


class StrSubclass(str):
    pass


def build_address_values(
    address_bytes: bytes, random_generator: random.Random | None = None
) -> list:
    """Build the same address in every form, and invalid values built from it."""
    lowercase_hex = address_bytes.hex()
    checksum_address = to_checksum_address(address_bytes)
    position = (random_generator or random.Random()).randrange(40)
    return [
        address_bytes,
        HexBytes(address_bytes),
        bytearray(address_bytes),
        memoryview(address_bytes),
        "0x" + lowercase_hex,
        "0X" + lowercase_hex.upper(),
        lowercase_hex,
        checksum_address,
        checksum_address.lower(),
        checksum_address[2:],
        "0x" + checksum_address[2:].swapcase(),
        StrSubclass(checksum_address),
        int.from_bytes(address_bytes, "big"),
        # 2 bytes per item: the number of items is not the number of bytes
        array.array("H", address_bytes),
        array.array("H", address_bytes * 2),
        # Invalid values
        address_bytes[:19],
        address_bytes + b"\x00",
        checksum_address.encode(),
        "0x" + lowercase_hex[:39],
        "0x" + lowercase_hex + "0",
        " " + checksum_address,
        "0x" + lowercase_hex[:position] + "g" + lowercase_hex[position + 1 :],
        "0x" + lowercase_hex[:position] + "\u0661" + lowercase_hex[position + 1 :],
        "0x" + lowercase_hex[:position] + "\ud800" + lowercase_hex[position + 1 :],
        "",
        "0x",
        None,
        1.0,
        [address_bytes],
    ]
