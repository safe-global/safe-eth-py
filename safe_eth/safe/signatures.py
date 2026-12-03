import safe_eth_native
from eth_keys import keys
from eth_keys.exceptions import BadSignature
from hexbytes import HexBytes

from safe_eth.eth.constants import NULL_ADDRESS
from safe_eth.eth.utils import fast_bytes_to_checksum_address, fast_to_checksum_address


def signature_split(signatures: bytes | str, pos: int = 0) -> tuple[int, int, int]:
    """
    Split the signature at ``pos`` into its v, r and s values.

    :param signatures: signatures in form of {bytes32 r}{bytes32 s}{uint8 v}
    :param pos: position of the signature
    :return: Tuple with v, r, s
    """
    signatures = HexBytes(signatures)
    signature_pos = 65 * pos
    if len(signatures[signature_pos : signature_pos + 65]) < 65:
        raise ValueError(f"Signature must be at least 65 bytes {signatures.hex()}")
    r = int.from_bytes(signatures[signature_pos : 32 + signature_pos], "big")
    s = int.from_bytes(signatures[32 + signature_pos : 64 + signature_pos], "big")
    v = signatures[64 + signature_pos]

    return v, r, s


def signature_to_bytes(v: int, r: int, s: int) -> bytes:
    """
    Convert ecdsa signature to bytes.

    :param v:
    :param r:
    :param s:
    :return: signature in form of {bytes32 r}{bytes32 s}{uint8 v}
    """
    return (
        r.to_bytes(32, byteorder="big")
        + s.to_bytes(32, byteorder="big")
        + v.to_bytes(1, byteorder="big")
    )


def signatures_to_bytes(signatures: list[tuple[int, int, int]]) -> bytes:
    """
    Convert signatures to bytes.

    :param signatures: list of tuples(v, r, s)
    :return: 65 bytes per signature
    """
    return b"".join([signature_to_bytes(v, r, s) for v, r, s in signatures])


def get_signing_address(signed_hash: bytes, v: int, r: int, s: int) -> str:
    """
    Recover the address that signed ``signed_hash``.

    :return: checksummed ethereum address, for example `0x568c93675A8dEb121700A6FAdDdfE7DFAb66Ae4A`
    :rtype: str or `NULL_ADDRESS` if signature is not valid
    """
    if (
        isinstance(signed_hash, bytes)
        and len(signed_hash) == 32
        and type(v) is int
        and type(r) is int
        and type(s) is int
    ):
        signer_address_bytes = safe_eth_native.ecrecover(signed_hash, v, r, s)
        if signer_address_bytes is None:
            return NULL_ADDRESS
        return fast_bytes_to_checksum_address(signer_address_bytes)
    return _get_signing_address_with_eth_keys(signed_hash, v, r, s)


def _get_signing_address_with_eth_keys(
    signed_hash: bytes, v: int, r: int, s: int
) -> str:
    try:
        public_key = keys.ecdsa_recover(signed_hash, keys.Signature(vrs=(v - 27, r, s)))
        return fast_to_checksum_address(public_key.to_canonical_address())
    except BadSignature:
        return NULL_ADDRESS
