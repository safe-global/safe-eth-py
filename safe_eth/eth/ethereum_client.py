import os
from collections.abc import Iterable, Sequence
from enum import Enum
from functools import cache, cached_property, wraps
from logging import getLogger
from typing import (
    Any,
    ClassVar,
    NamedTuple,
    NoReturn,
    Optional,
    cast,
)

import eth_abi
from eth_abi.exceptions import DecodingError
from eth_account import Account
from eth_account.signers.local import LocalAccount
from eth_typing import URI, BlockNumber, ChecksumAddress, Hash32, HexAddress, HexStr
from hexbytes import HexBytes
from web3 import AsyncWeb3, HTTPProvider, Web3
from web3._utils.abi import map_abi_data
from web3._utils.method_formatters import (
    block_result_formatter,
    receipt_formatter,
    trace_list_result_formatter,
    transaction_result_formatter,
)
from web3._utils.normalizers import BASE_RETURN_NORMALIZERS
from web3._utils.rpc_abi import RPC
from web3.contract.contract import ContractFunction
from web3.exceptions import (
    BlockNotFound,
    TimeExhausted,
    TransactionNotFound,
    Web3Exception,
)
from web3.middleware import ExtraDataToPOAMiddleware
from web3.types import (
    BlockData,
    BlockIdentifier,
    BlockTrace,
    FilterParams,
    FilterTrace,
    LogReceipt,
    Nonce,
    TraceFilterParams,
    TxData,
    TxParams,
    TxReceipt,
    Wei,
)

from safe_eth.eth.utils import (
    fast_is_checksum_address,
    fast_to_checksum_address,
    mk_contract_address,
    mk_contract_address_2,
)
from safe_eth.util import chunks

from ..util.environment import get_bool_env
from ..util.http import prepare_http_session, wrap_http_exceptions
from ..util.util import to_0x_hex_str
from .constants import (
    ERC20_721_TRANSFER_TOPIC,
    GAS_CALL_DATA_BYTE,
    GAS_CALL_DATA_ZERO_BYTE,
    NULL_ADDRESS,
    SAFE_SINGLETON_FACTORY_ADDRESS,
)
from .contracts import get_erc20_contract, get_erc721_contract
from .ethereum_network import EthereumNetwork, EthereumNetworkNotSupported
from .exceptions import (
    BatchCallFunctionFailed,
    ChainIdIsRequired,
    ContractAlreadyDeployed,
    EthereumClientConnectionException,
    FromAddressNotFound,
    GasLimitExceeded,
    InsufficientFunds,
    InvalidERC20Info,
    InvalidERC721Info,
    InvalidNonce,
    NonceTooHigh,
    NonceTooLow,
    ReplacementTransactionUnderpriced,
    SenderAccountNotFoundInNode,
    TraceNotFound,
    TransactionAlreadyImported,
    TransactionGasPriceTooLow,
    TransactionQueueLimitReached,
    UnknownAccount,
)
from .typing import BalanceDict, EthereumData, EthereumHash, LogReceiptDecoded
from .utils import decode_string_or_bytes32

logger = getLogger(__name__)


# Mapping of node error messages (Geth / Parity / OpenEthereum) to typed exceptions.
#     - https://github.com/openethereum/openethereum/blob/main/rpc/src/v1/helpers/errors.rs
#     - https://github.com/ethereum/go-ethereum/blob/master/core/error.go
#     - https://github.com/ethereum/go-ethereum/blob/master/core/tx_pool.go
#     - https://gist.github.com/kunal365roy/3c37ac9d1c3aaf31140f7c5faa083932
_TX_ERROR_MAPPING_RAW: dict[str, type[Exception]] = {
    "EIP-155": ChainIdIsRequired,
    "Transaction with the same hash was already imported": TransactionAlreadyImported,
    "replacement transaction underpriced": ReplacementTransactionUnderpriced,
    # https://github.com/ethereum/go-ethereum/blob/eaccdba4ab310e3fb98edbc4b340b5e7c4d767fd/core/tx_pool.go#L72
    "There is another transaction with same nonce in the queue": ReplacementTransactionUnderpriced,
    # https://github.com/openethereum/openethereum/blob/f1dc6821689c7f47d8fd07dfc0a2c5ad557b98ec/crates/rpc/src/v1/helpers/errors.rs#L374
    "There are too many transactions in the queue. Your transaction was dropped due to limit. Try increasing "
    "the fee": TransactionQueueLimitReached,
    # https://github.com/openethereum/openethereum/blob/f1dc6821689c7f47d8fd07dfc0a2c5ad557b98ec/crates/rpc/src/v1/helpers/errors.rs#L380
    "txpool is full": TransactionQueueLimitReached,
    # https://github.com/ethereum/go-ethereum/blob/eaccdba4ab310e3fb98edbc4b340b5e7c4d767fd/core/tx_pool.go#L68
    "transaction underpriced": TransactionGasPriceTooLow,
    # https://github.com/ethereum/go-ethereum/blob/eaccdba4ab310e3fb98edbc4b340b5e7c4d767fd/core/tx_pool.go#L64
    "Transaction gas price is too low": TransactionGasPriceTooLow,
    # https://github.com/openethereum/openethereum/blob/f1dc6821689c7f47d8fd07dfc0a2c5ad557b98ec/crates/rpc/src/v1/helpers/errors.rs#L386
    "from not found": FromAddressNotFound,
    "correct nonce": InvalidNonce,
    "nonce too low": NonceTooLow,
    # https://github.com/ethereum/go-ethereum/blob/bbfb1e4008a359a8b57ec654330c0e674623e52f/core/error.go#L46
    "nonce too high": NonceTooHigh,
    # https://github.com/ethereum/go-ethereum/blob/bbfb1e4008a359a8b57ec654330c0e674623e52f/core/error.go#L46
    "insufficient funds": InsufficientFunds,
    # https://github.com/openethereum/openethereum/blob/f1dc6821689c7f47d8fd07dfc0a2c5ad557b98ec/crates/rpc/src/v1/helpers/errors.rs#L389
    "doesn't have enough funds": InsufficientFunds,
    "sender account not recognized": SenderAccountNotFoundInNode,
    "No Signer available": SenderAccountNotFoundInNode,  # Anvil
    "unknown account": UnknownAccount,
    "exceeds block gas limit": GasLimitExceeded,  # Geth
    "exceeds current gas limit": GasLimitExceeded,
    # https://github.com/openethereum/openethereum/blob/f1dc6821689c7f47d8fd07dfc0a2c5ad557b98ec/crates/rpc/src/v1/helpers/errors.rs#L392
}

# Pre-lowercase so we don't do it on every call
_TX_ERROR_MAPPING: dict[str, type[Exception]] = {
    reason.lower(): exc for reason, exc in _TX_ERROR_MAPPING_RAW.items()
}


def map_tx_exception(exc: Exception) -> NoReturn:
    """
    Re-raise ``exc`` as a typed exception based on its message, or unchanged.

    Shared between the sync and async tx-sending wrappers.
    """
    str_exc = str(exc).lower()
    for reason, custom_exception in _TX_ERROR_MAPPING.items():
        if reason in str_exc:
            raise custom_exception(str(exc)) from exc
    raise exc


def tx_with_exception_handling(func):
    @wraps(func)
    def with_exception_handling(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except (Web3Exception, ValueError) as exc:
            map_tx_exception(exc)

    return with_exception_handling


# --- Pure (I/O-free) helpers shared between EthereumClient and AsyncEthereumClient ---
# They build JSON-RPC payloads and process the responses so the sync and async
# clients only differ in the transport (``requests`` vs ``aiohttp``), avoiding
# duplicated logic.


def build_jsonrpc_batch_payload(
    entries: Sequence[tuple[str, Sequence[Any]]],
) -> list[dict[str, Any]]:
    """
    Build a JSON-RPC 2.0 batch payload.

    :param entries: Iterable of ``(method, params)`` tuples
    :return: List of JSON-RPC request dictionaries with sequential ``id``
    """
    return [
        {"id": i, "jsonrpc": "2.0", "method": method, "params": list(params)}
        for i, (method, params) in enumerate(entries)
    ]


def format_tx_traces(tx_hash: EthereumHash, tx_traces: Any) -> list[FilterTrace]:
    """
    Decode the raw traces of a tx.

    :param tx_hash: Tx the traces belong to, used in the error message
    :param tx_traces: Raw ``trace_transaction`` result
    :return: Decoded traces
    :raises TraceNotFound: If the node returned ``null``, as it does for a tx it
        does not know
    """
    if tx_traces is None:
        raise TraceNotFound(
            f"Traces for tx-hash={to_0x_hex_str(HexBytes(tx_hash))} not found"
        )
    return trace_list_result_formatter(tx_traces)


def process_raw_batch_results(
    results: Any, payload_chunk: Sequence[dict[str, Any]]
) -> Iterable[Any]:
    """
    Validate a JSON-RPC batch response and yield the ``result`` of each entry.

    The results are sorted by ``id`` (some nodes like Erigon answer out of order).

    :param results: Parsed JSON response for ``payload_chunk``
    :param payload_chunk: The request payload that produced ``results``
    :return: Generator yielding each ``result`` value
    :raises ValueError: If the node returned an error or a malformed response
    """
    # Some nodes return a json instead of a list on error, others a list of one element
    if (isinstance(results, dict) and "error" in results) or (
        isinstance(results, list) and len(results) == 1 and "error" in results[0]
    ):
        logger.error(
            "Batch request problem with payload=%s, result=%s)", payload_chunk, results
        )
        raise ValueError(f"Batch request error: {results}")

    if len(results) != len(payload_chunk):
        logger.error(
            "Different number of results than payload requests were returned doing raw batch request "
            "with payload=%s result=%s",
            payload_chunk,
            results,
        )
        raise ValueError(
            "Batch request error: Different number of results than payload requests were returned"
        )

    for query, result in zip(
        payload_chunk, sorted(results, key=lambda x: x["id"]), strict=False
    ):
        if "result" not in result:
            message = f"Batch request problem with payload=`{query}` result={result}"
            logger.error(message)
            raise ValueError(f"Batch request error: {message}")
        yield result["result"]


def build_eth_call_queries(
    payloads: Sequence[dict[str, Any]],
    block_identifier: BlockIdentifier | None = "latest",
) -> list[dict[str, Any]]:
    """
    Build ``eth_call`` JSON-RPC queries from ``batch_call`` payloads.

    :param payloads: Dictionaries with at least ``data``, ``to`` and ``output_type``
    :param block_identifier:
    :return: List of JSON-RPC ``eth_call`` request dictionaries
    :raises ValueError: If a required key is missing in a payload
    """
    block = (
        hex(block_identifier) if isinstance(block_identifier, int) else block_identifier
    )
    queries = []
    for i, payload in enumerate(payloads):
        for required_key in ("data", "to", "output_type"):
            if required_key not in payload:
                raise ValueError(f"`{required_key}` not present in payload")
        query_params = {"to": payload["to"], "data": payload["data"]}
        if "from" in payload:
            query_params["from"] = payload["from"]
        queries.append(
            {
                "jsonrpc": "2.0",
                "method": "eth_call",
                "params": [query_params, block],
                "id": i,
            }
        )
    return queries


def validate_batch_chunk(results: Any, chunk: Sequence[dict[str, Any]]) -> list[Any]:
    """
    Validate the response of an ``eth_call`` batch chunk.

    :param results: Parsed JSON response
    :param chunk: Request payload that produced ``results``
    :return: ``results`` unchanged if valid
    :raises ValueError: If the node returned an error or a different number of results
    """
    if isinstance(results, dict) and "error" in results:
        logger.error(
            "Batch call custom problem with payload=%s, result=%s)", chunk, results
        )
        raise ValueError(f"Batch request error: {results}")
    if len(results) != len(chunk):
        logger.error(
            "Different number of results than payload requests were returned "
            "doing batch call custom with payload=%s result=%s",
            chunk,
            results,
        )
        raise ValueError(
            "Batch request error: Different number of results than payload requests were returned"
        )
    return results


def decode_eth_call_results(
    payloads: Sequence[dict[str, Any]], all_results: Sequence[dict[str, Any]]
) -> tuple[list[Any | None], list[str]]:
    """
    ABI-decode the results of an ``eth_call`` batch.

    :param payloads: The ``batch_call`` payloads (provide ``output_type`` and optional ``fn_name``)
    :param all_results: JSON-RPC results for ``payloads`` (any order, sorted here by ``id``)
    :return: Tuple ``(decoded_values, errors)``
    """
    return_values: list[Any | None] = []
    errors: list[str] = []
    for payload, result in zip(
        payloads, sorted(all_results, key=lambda x: x["id"]), strict=False
    ):
        if "error" in result:
            fn_name = payload.get("fn_name", to_0x_hex_str(HexBytes(payload["data"])))
            errors.append(f"`{fn_name}`: {result['error']}")
            return_values.append(None)
        else:
            output_type = payload["output_type"]
            try:
                decoded_values = eth_abi.decode(output_type, HexBytes(result["result"]))
                normalized_data = map_abi_data(
                    BASE_RETURN_NORMALIZERS, output_type, decoded_values
                )
                if len(normalized_data) == 1:
                    return_values.append(normalized_data[0])
                else:
                    return_values.append(normalized_data)
            except (DecodingError, OverflowError):
                fn_name = payload.get(
                    "fn_name", to_0x_hex_str(HexBytes(payload["data"]))
                )
                errors.append(f"`{fn_name}`: DecodingError, cannot decode")
                return_values.append(None)
    return return_values, errors


class EthereumTxSent(NamedTuple):
    tx_hash: bytes
    tx: TxParams
    contract_address: ChecksumAddress | None


class Erc20Info(NamedTuple):
    name: str
    symbol: str
    decimals: int


class Erc721Info(NamedTuple):
    name: str
    symbol: str


class TokenBalance(NamedTuple):
    token_address: str
    balance: int


class TxSpeed(Enum):
    SLOWEST = 0
    VERY_SLOW = 1
    SLOW = 2
    NORMAL = 3
    FAST = 4
    VERY_FAST = 5
    FASTEST = 6


DEFAULT_ETHEREUM_NODE_URL = URI("http://localhost:8545")


@cache
def get_auto_ethereum_client() -> "EthereumClient":
    """
    Build a singleton `EthereumClient` configured with environment variables.

    Environment variables:
        - `ETHEREUM_NODE_URL`: `http://localhost:8545` by default.
        - `ETHEREUM_RPC_TIMEOUT`: `10` by default.
        - `ETHEREUM_RPC_SLOW_TIMEOUT`: `60` by default.
        - `ETHEREUM_RPC_RETRY_COUNT`: `1` by default.
        - `ETHEREUM_RPC_BATCH_REQUEST_MAX_SIZE`: `500` by default.
        - `ETHEREUM_RPC_CCIP_READ_ENABLED`: `false` by default.

    :return: A configured singleton of EthereumClient
    """
    try:
        from django.conf import settings  # noqa: PLC0415

        ethereum_node_url = settings.ETHEREUM_NODE_URL
    except ModuleNotFoundError:
        ethereum_node_url = os.environ.get(
            "ETHEREUM_NODE_URL", DEFAULT_ETHEREUM_NODE_URL
        )
    return EthereumClient(
        ethereum_node_url,
        provider_timeout=int(os.environ.get("ETHEREUM_RPC_TIMEOUT", "10")),
        slow_provider_timeout=int(os.environ.get("ETHEREUM_RPC_SLOW_TIMEOUT", "60")),
        retry_count=int(os.environ.get("ETHEREUM_RPC_RETRY_COUNT", "1")),
        batch_request_max_size=int(
            os.environ.get("ETHEREUM_RPC_BATCH_REQUEST_MAX_SIZE", "500")
        ),
        ccip_read_enabled=get_bool_env("ETHEREUM_RPC_CCIP_READ_ENABLED"),
    )


class EthereumClientManager:
    def __init__(self, ethereum_client: "EthereumClient"):
        self.ethereum_client = ethereum_client
        self.ethereum_node_url = ethereum_client.ethereum_node_url
        self.w3 = ethereum_client.w3
        self.slow_w3 = ethereum_client.slow_w3
        self.http_session = ethereum_client.http_session
        self.timeout = ethereum_client.timeout
        self.slow_timeout = ethereum_client.slow_timeout


class BatchCallManager(EthereumClientManager):
    def batch_call_custom(
        self,
        payloads: Iterable[dict[str, Any]],
        raise_exception: bool = True,
        block_identifier: BlockIdentifier | None = "latest",
        batch_size: int | None = None,
    ) -> list[Any | None]:
        """
        Do batch requests of multiple contract calls (`eth_call`).

        :param payloads: Iterable of Dictionaries with at least {'data': '<hex-string>',
            'output_type': <solidity-output-type>, 'to': '<checksummed-address>'}. `from` can also be provided and if
            `fn_name` is provided it will be used for debugging purposes
        :param raise_exception: If False, exception will not be raised if there's any problem and instead `None` will
            be returned as the value
        :param block_identifier: `latest` by default
        :param batch_size: If `payload` length is bigger than size, it will be split into smaller chunks before
            sending to the server
        :return: List with the ABI decoded return values
        :raises EthereumClientConnectionException: If the node cannot be reached or
            answers with a non ok status
        :raises ValueError: If there's any problem with the call and raise_exception=True
        """
        payloads = list(payloads)
        if not payloads:
            return []

        queries = build_eth_call_queries(payloads, block_identifier)
        batch_size = batch_size or self.ethereum_client.batch_request_max_size
        all_results = []
        for chunk in chunks(queries, batch_size):
            with wrap_http_exceptions(
                self.ethereum_node_url, EthereumClientConnectionException
            ):
                response = self.http_session.post(
                    self.ethereum_node_url, json=chunk, timeout=self.slow_timeout
                )
                if not response.ok:
                    raise EthereumClientConnectionException(
                        f"Error connecting to {self.ethereum_node_url}: {response.text}"
                    )
                all_results.extend(validate_batch_chunk(response.json(), chunk))

        return_values, errors = decode_eth_call_results(payloads, all_results)
        if errors and raise_exception:
            raise BatchCallFunctionFailed(f"Errors returned {errors}")
        return return_values

    def batch_call(
        self,
        contract_functions: Iterable[ContractFunction],
        from_address: ChecksumAddress | None = None,
        raise_exception: bool = True,
        block_identifier: BlockIdentifier | None = "latest",
    ) -> list[Any | None]:
        """
        Do batch requests of multiple contract calls.

        :param contract_functions: Iterable of contract functions using web3.py contracts. For instance, a valid
            argument would be [erc20_contract.functions.balanceOf(address), erc20_contract.functions.decimals()]
        :param from_address: Use this address as `from` in every call if provided
        :param block_identifier: `latest` by default
        :param raise_exception: If False, exception will not be raised if there's any problem and instead `None` will
            be returned as the value.
        :return: List with the ABI decoded return values
        """
        if not contract_functions:
            return []
        payloads = self._build_call_payloads(contract_functions, from_address)
        return self.batch_call_custom(
            payloads, raise_exception=raise_exception, block_identifier=block_identifier
        )

    @staticmethod
    def _build_call_payloads(
        contract_functions: Iterable[ContractFunction],
        from_address: ChecksumAddress | None = None,
    ) -> list[dict[str, Any]]:
        """Build ``batch_call_custom`` payloads from contract functions (pure, shared with async)."""
        params: TxParams = {"gas": Wei(0), "gasPrice": Wei(0)}
        payloads = []
        for contract_function in contract_functions:
            if not contract_function.address:
                raise ValueError(
                    f"Missing address for batch_call in `{contract_function.fn_name}`"
                )
            payload = {
                "to": contract_function.address,
                "data": contract_function.build_transaction(params)["data"],
                "output_type": [
                    output["type"] for output in contract_function.abi["outputs"]
                ],
                "fn_name": contract_function.fn_name,  # For debugging purposes
            }
            if from_address:
                payload["from"] = from_address
            payloads.append(payload)
        return payloads

    def batch_call_same_function(
        self,
        contract_function: ContractFunction,
        contract_addresses: Sequence[ChecksumAddress],
        from_address: ChecksumAddress | None = None,
        raise_exception: bool = True,
        block_identifier: BlockIdentifier | None = "latest",
    ) -> list[Any | None]:
        """
        Do batch requests using the same function to multiple address.

        ``batch_call`` could be used to achieve that,
        but generating the ContractFunction is slow, so this function allows to use the same contract_function for
        multiple addresses.

        :param contract_function:
        :param contract_addresses:
        :param from_address:
        :param raise_exception:
        :param block_identifier:
        :return:
        """
        if contract_function is None:
            raise ValueError("Contract function is required")

        if not contract_addresses:
            return []

        payloads = self._build_same_function_payloads(
            contract_function, contract_addresses, from_address
        )
        return self.batch_call_custom(
            payloads, raise_exception=raise_exception, block_identifier=block_identifier
        )

    @staticmethod
    def _build_same_function_payloads(
        contract_function: ContractFunction,
        contract_addresses: Sequence[ChecksumAddress],
        from_address: ChecksumAddress | None = None,
    ) -> list[dict[str, Any]]:
        """
        Build ``batch_call_custom`` payloads that reuse one function for many addresses.

        Pure, shared with async.
        """
        # Build transaction needs an `address` set, but we don't want to mutate
        # the caller's contract_function — preserve and restore it.
        original_address = contract_function.address
        contract_function.address = NULL_ADDRESS  # It's required by web3.py
        try:
            params: TxParams = {"gas": Wei(0), "gasPrice": Wei(0)}
            data = contract_function.build_transaction(params)["data"]
            output_type = [
                output["type"] for output in contract_function.abi["outputs"]
            ]
            fn_name = contract_function.fn_name
        finally:
            contract_function.address = original_address

        payloads = []
        for contract_address in contract_addresses:
            payload = {
                "to": contract_address,
                "data": data,
                "output_type": output_type,
                "fn_name": fn_name,  # For debugging purposes
            }
            if from_address:
                payload["from"] = from_address
            payloads.append(payload)
        return payloads


class Erc20Manager(EthereumClientManager):
    """Manager for ERC20 operations."""

    # keccak('Transfer(address,address,uint256)')
    # ddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef
    TRANSFER_TOPIC = HexBytes(ERC20_721_TRANSFER_TOPIC)

    def decode_logs(self, logs: Sequence[LogReceipt]):
        decoded_logs = []
        for log in logs:
            decoded = self._decode_transfer_log(log["data"], log["topics"])
            if decoded:
                log_copy = dict(log)
                log_copy["args"] = decoded
                decoded_logs.append(log_copy)
        return decoded_logs

    def _decode_transfer_log(
        self, data: EthereumData, topics: Sequence[bytes]
    ) -> dict[str, Any] | None:
        topics_len = len(topics)
        if topics_len and topics[0] == self.TRANSFER_TOPIC:
            if topics_len == 1:
                # Not standard Transfer(address from, address to, uint256 unknown)
                # 1 topic (transfer topic)
                try:
                    _from, to, unknown = eth_abi.decode(
                        ["address", "address", "uint256"], HexBytes(data)
                    )
                    return {
                        "from": fast_to_checksum_address(_from),
                        "to": fast_to_checksum_address(to),
                        "unknown": unknown,
                    }
                except DecodingError:
                    logger.warning(
                        "Cannot decode Transfer event `address from, address to, uint256 unknown` from data=%s",
                        data.hex() if isinstance(data, bytes) else data,
                    )
                    return None
            elif topics_len == 3:
                # ERC20 Transfer(address indexed from, address indexed to, uint256 value)
                # 3 topics (transfer topic + from + to)
                value_data = HexBytes(data)
                try:
                    value = eth_abi.decode(["uint256"], value_data)[0]
                except DecodingError:
                    logger.warning(
                        "Cannot decode Transfer event `uint256 value` from data=%s",
                        to_0x_hex_str(value_data),
                    )
                    return None
                from_to_data = b"".join(topics[1:])
                try:
                    _from, to = (
                        fast_to_checksum_address(address)
                        for address in eth_abi.decode(
                            ["address", "address"], from_to_data
                        )
                    )
                    return {"from": _from, "to": to, "value": value}
                except DecodingError:
                    logger.warning(
                        "Cannot decode Transfer event `address from, address to` from topics=%s",
                        to_0x_hex_str(from_to_data),
                    )
                    return None
            elif topics_len == 4:
                # ERC712 Transfer(address indexed from, address indexed to, uint256 indexed tokenId)
                # 4 topics (transfer topic + from + to + tokenId)
                from_to_token_id_data = b"".join(topics[1:])
                try:
                    _from, to, token_id = eth_abi.decode(
                        ["address", "address", "uint256"], from_to_token_id_data
                    )
                    _from, to = [
                        fast_to_checksum_address(address) for address in (_from, to)
                    ]
                    return {"from": _from, "to": to, "tokenId": token_id}
                except DecodingError:
                    logger.warning(
                        "Cannot decode Transfer event `address from, address to` from topics=%s",
                        to_0x_hex_str(from_to_token_id_data),
                    )
                    return None
        return None

    def get_balance(
        self, address: ChecksumAddress, token_address: ChecksumAddress
    ) -> int:
        """
        Get balance of address for `erc20_address`.

        :param address: owner address
        :param token_address: erc20 token address
        :return: balance
        """
        return (
            get_erc20_contract(self.w3, token_address)
            .functions.balanceOf(address)
            .call()
        )

    def get_balances(
        self,
        address: ChecksumAddress,
        token_addresses: Sequence[ChecksumAddress],
        include_native_balance: bool = True,
    ) -> list[BalanceDict]:
        """
        Get balances for Ether and tokens for an `address`.

        :param address: Owner address checksummed
        :param token_addresses: token addresses to check
        :param include_native_balance: if `True` returns also the native token balance
        :return: ``List[BalanceDict]``
        """
        balances = self.ethereum_client.batch_call_same_function(
            get_erc20_contract(self.ethereum_client.w3).functions.balanceOf(address),
            token_addresses,
            raise_exception=False,
        )
        return_balances = self._build_balance_dicts(token_addresses, balances)

        if not include_native_balance:
            return return_balances

        # Add ether balance response
        return [
            BalanceDict(
                balance=self.ethereum_client.get_balance(address), token_address=None
            )
        ] + return_balances

    @staticmethod
    def _build_balance_dicts(
        token_addresses: Sequence[ChecksumAddress], balances: Sequence[Any]
    ) -> list[BalanceDict]:
        """Build ``BalanceDict`` list from raw balances (pure, shared with async)."""
        return [
            BalanceDict(
                balance=balance if isinstance(balance, int) else 0,
                token_address=token_address,
            )
            for token_address, balance in zip(token_addresses, balances, strict=False)
        ]

    @staticmethod
    def _build_fn_call_data(w3: Web3, erc20_address: ChecksumAddress, fn_name: str):
        """
        Build the calldata for a no-arg ERC20 function (``name``, ``symbol``...).

        Pure helper (no I/O) shared with the async client.
        """
        erc20 = get_erc20_contract(w3, erc20_address)
        return getattr(erc20.functions, fn_name)().build_transaction(
            {"gas": Wei(0), "gasPrice": Wei(0)}
        )["data"]

    def get_name(self, erc20_address: ChecksumAddress) -> str:
        data = self._build_fn_call_data(self.w3, erc20_address, "name")
        return decode_string_or_bytes32(
            self.w3.eth.call({"to": erc20_address, "data": data})
        )

    def get_symbol(self, erc20_address: ChecksumAddress) -> str:
        data = self._build_fn_call_data(self.w3, erc20_address, "symbol")
        return decode_string_or_bytes32(
            self.w3.eth.call({"to": erc20_address, "data": data})
        )

    def get_decimals(self, erc20_address: ChecksumAddress) -> int:
        erc20 = get_erc20_contract(self.w3, erc20_address)
        return erc20.functions.decimals().call()

    def get_info(self, erc20_address: ChecksumAddress) -> Erc20Info:
        """
        Get erc20 information (`name`, `symbol` and `decimals`).

        Use batching to get all info in the same request.

        :param erc20_address:
        :return: Erc20Info
        :raises InvalidERC20Info: If the node cannot be reached, answers with a non ok
            status, or the address is not a valid ERC20
        """
        with wrap_http_exceptions(
            self.ethereum_client.ethereum_node_url, InvalidERC20Info
        ):
            # Building the payload queries the node through web3
            payload = self._build_info_payload(erc20_address)
            response = self.http_session.post(
                self.ethereum_client.ethereum_node_url,
                json=payload,
                timeout=self.slow_timeout,
            )
            if not response.ok:
                raise InvalidERC20Info(response.content)
            return self._parse_info_response(erc20_address, response.json())

    def _build_info_payload(
        self, erc20_address: ChecksumAddress
    ) -> list[dict[str, Any]]:
        """Build the ``eth_call`` batch payload to fetch ``name``, ``symbol`` and ``decimals``."""
        erc20 = get_erc20_contract(self.w3, erc20_address)
        params: TxParams = {
            "gas": Wei(0),
            "gasPrice": Wei(0),
        }  # Prevent executing tx, we are just interested on `data`
        datas = [
            erc20.functions.name().build_transaction(params)["data"],
            erc20.functions.symbol().build_transaction(params)["data"],
            erc20.functions.decimals().build_transaction(params)["data"],
        ]
        return [
            {
                "id": i,
                "jsonrpc": "2.0",
                "method": "eth_call",
                "params": [{"to": erc20_address, "data": data}, "latest"],
            }
            for i, data in enumerate(datas)
        ]

    @staticmethod
    def _parse_info_response(
        erc20_address: ChecksumAddress, response_json: Any
    ) -> Erc20Info:
        """Parse the JSON-RPC response built by :meth:`_build_info_payload` into ``Erc20Info``."""
        try:
            response_json = sorted(response_json, key=lambda x: x["id"])
            errors = [r["error"] for r in response_json if "error" in r]
            if errors:
                raise InvalidERC20Info(f"{erc20_address} - {errors}")
            results = [HexBytes(r["result"]) for r in response_json]
            name = decode_string_or_bytes32(results[0])
            symbol = decode_string_or_bytes32(results[1])
            decimals = eth_abi.decode(["uint8"], results[2])[0]
            return Erc20Info(name, symbol, decimals)
        except (Web3Exception, DecodingError, ValueError) as e:
            raise InvalidERC20Info from e

    def get_total_transfer_history(
        self,
        addresses: Sequence[ChecksumAddress] | None = None,
        from_block: BlockIdentifier = BlockNumber(0),
        to_block: BlockIdentifier | None = None,
        token_address: ChecksumAddress | None = None,
    ) -> list[LogReceiptDecoded]:
        """
        Get events for erc20 and erc721 transfers from and to an `address`.

        We decode it manually.
        Example of an erc20 event:

        .. code-block:: python

            {'logIndex': 0,
             'transactionIndex': 0,
             'transactionHash': HexBytes('0x4d0f25313603e554e3b040667f7f391982babbd195c7ae57a8c84048189f7794'),
             'blockHash': HexBytes('0x90fa67d848a0eaf3be625235dae28815389f5292d4465c48d1139f0c207f8d42'),
             'blockNumber': 791,
             'address': '0xf7d0Bd47BF3214494E7F5B40E392A25cb4788620',
             'data': '0x000000000000000000000000000000000000000000000000002001f716742000',
             'topics': [HexBytes('0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'),
              HexBytes('0x000000000000000000000000f5984365fca2e3bc7d2e020abb2c701df9070eb7'),
              HexBytes('0x0000000000000000000000001df62f291b2e969fb0849d99d9ce41e2f137006e')],
             'type': 'mined'
             'args': {'from': '0xf5984365FcA2e3bc7D2E020AbB2c701DF9070eB7',
                      'to': '0x1dF62f291b2E969fB0849d99D9Ce41e2F137006e',
                      'value': 9009360000000000
                     }
            }
            An example of an erc721 event
            {'address': '0x6631FcbB50677DfC6c02CCDcc03a8f68Db427a64',
             'blockHash': HexBytes('0x95c71c6c9373e9a8ca2c767dda1cd5083eb6addcce36fc216c9e1f458d6970f9'),
             'blockNumber': 5341681,
             'data': '0x',
             'logIndex': 0,
             'removed': False,
             'topics': [HexBytes('0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'),
              HexBytes('0x0000000000000000000000000000000000000000000000000000000000000000'),
              HexBytes('0x000000000000000000000000b5239c032ab9fb5abfc3903e770a4b6a9095542c'),
              HexBytes('0x0000000000000000000000000000000000000000000000000000000000000063')],
             'transactionHash': HexBytes('0xce8c8af0503e6f8a421345c10cdf92834c95186916a3f5b1437d2bba63d2db9e'),
             'transactionIndex': 0,
             'transactionLogIndex': '0x0',
             'type': 'mined',
             'args': {'from': '0x0000000000000000000000000000000000000000',
                      'to': '0xb5239C032AB9fB5aBFc3903e770A4B6a9095542C',
                      'tokenId': 99
                     }
             }
            An example of unknown transfer event (no indexed parts), could be a ERC20 or ERC721 transfer:
            {'address': '0x6631FcbB50677DfC6c02CCDcc03a8f68Db427a64',
             'blockHash': HexBytes('0x95c71c6c9373e9a8ca2c767dda1cd5083eb6addcce36fc216c9e1f458d6970f9'),
             'blockNumber': 5341681,
             'data': '0x',
             'logIndex': 0,
             'removed': False,
             'topics': [HexBytes('0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'),
              HexBytes('0x0000000000000000000000000000000000000000000000000000000000000000'),
              HexBytes('0x000000000000000000000000b5239c032ab9fb5abfc3903e770a4b6a9095542c'),
              HexBytes('0x0000000000000000000000000000000000000000000000000000000000000063')],
             'transactionHash': HexBytes('0xce8c8af0503e6f8a421345c10cdf92834c95186916a3f5b1437d2bba63d2db9e'),
             'transactionIndex': 0,
             'transactionLogIndex': '0x0',
             'type': 'mined',
             'args': {'from': '0x0000000000000000000000000000000000000000',
                      'to': '0xb5239C032AB9fB5aBFc3903e770A4B6a9095542C',
                      'unknown': 99
                     }
             }

        :param addresses: Search events `from` and `to` these `addresses`. If not, every transfer event within the
            range will be retrieved
        :param from_block: Block to start querying from
        :param to_block: Block to stop querying from
        :param token_address: Address of the token
        :return: List of events sorted by blockNumber
        """
        all_topics, parameters = self._build_transfer_history_filters(
            addresses, from_block, to_block, token_address
        )
        # Do the request to `eth_getLogs` once per topics filter
        events_per_topic = [
            self.slow_w3.eth.get_logs({**parameters, "topics": topics})
            for topics in all_topics
        ]
        return self._decode_and_sort_transfer_events(events_per_topic)

    def _build_transfer_history_filters(
        self,
        addresses: Sequence[ChecksumAddress] | None,
        from_block: BlockIdentifier,
        to_block: BlockIdentifier | None,
        token_address: ChecksumAddress | None,
    ) -> tuple[list[Sequence[Any]], FilterParams]:
        """Build the ``eth_getLogs`` topics filters and base parameters (pure helper)."""
        topic_0 = to_0x_hex_str(self.TRANSFER_TOPIC)
        if addresses:
            addresses_encoded = [
                to_0x_hex_str(eth_abi.encode(["address"], [address]))
                for address in addresses
            ]
            # Topics for transfer `to` and `from` an address
            all_topics: list[Sequence[Any]] = [
                [topic_0, addresses_encoded],  # Topics from
                [topic_0, None, addresses_encoded],  # Topics to
            ]
        else:
            all_topics = [[topic_0]]  # All transfer events
        parameters: FilterParams = {"fromBlock": from_block}
        if to_block:
            parameters["toBlock"] = to_block
        if token_address:
            parameters["address"] = token_address
        return all_topics, parameters

    def _decode_and_sort_transfer_events(
        self, events_per_topic: Sequence[Sequence[LogReceipt]]
    ) -> list[LogReceiptDecoded]:
        """
        Decode and sort transfer events.

        Pick valid ERC20/ERC721 Transfer events (both share the same signature) and
        deduplicate events that match more than one topics filter (e.g. a transfer
        where both ``from`` and ``to`` are searched).
        """
        erc20_events: list[LogReceiptDecoded] = []
        seen: set = set()
        for events in events_per_topic:
            for event in events:
                key = (event["transactionHash"], event["logIndex"])
                if key in seen:
                    continue
                event_args = self._decode_transfer_log(event["data"], event["topics"])
                if event_args:
                    seen.add(key)
                    erc20_events.append(LogReceiptDecoded(**event, args=event_args))
        erc20_events.sort(key=lambda x: x["blockNumber"])
        return erc20_events

    def get_transfer_history(
        self,
        from_block: int,
        to_block: int | None = None,
        from_address: str | None = None,
        to_address: str | None = None,
        token_address: str | None = None,
    ) -> list[dict[str, Any]]:
        """
        Get events for erc20/erc721 transfers.

        DON'T USE, it will fail in some cases until they fix https://github.com/ethereum/web3.py/issues/1351
        At least one of `from_address`, `to_address` or `token_address` must be
        defined. Example of decoded event:

        .. code-block:: python

            {
                "args": {
                    "from": "0x1Ce67Ea59377A163D47DFFc9BaAB99423BE6EcF1",
                    "to": "0xaE9E15896fd32E59C7d89ce7a95a9352D6ebD70E",
                    "value": 15000000000000000
                },
                "event": "Transfer",
                "logIndex": 42,
                "transactionIndex": 60,
                "transactionHash": "0x71d6d83fef3347bad848e83dfa0ab28296e2953de946ee152ea81c6dfb42d2b3",
                "address": "0xfecA834E7da9D437645b474450688DA9327112a5",
                "blockHash": "0x054de9a496fc7d10303068cbc7ee3e25181a3b26640497859a5e49f0342e7db2",
                "blockNumber": 7265022
            }

        :param from_block: Block to start querying from
        :param to_block: Block to stop querying from
        :param from_address: Address sending the erc20 transfer
        :param to_address: Address receiving the erc20 transfer
        :param token_address: Address of the token
        :return: List of events (decoded)
        :raises requests.exceptions.ReadTimeout: This method queries the node through
            the ``web3`` provider, which raises the ``requests`` exceptions directly
        """
        assert from_address or to_address or token_address, (
            "At least one parameter must be provided"
        )

        erc20 = get_erc20_contract(self.slow_w3)

        argument_filters = {}
        if from_address:
            argument_filters["from"] = from_address
        if to_address:
            argument_filters["to"] = to_address

        return erc20.events.Transfer.create_filter(
            from_block=from_block,
            to_block=to_block,
            address=token_address,
            argument_filters=argument_filters,
        ).get_all_entries()

    def send_tokens(
        self,
        to: str,
        amount: int,
        erc20_address: ChecksumAddress,
        private_key: str,
        nonce: int | None = None,
        gas_price: int | None = None,
        gas: int | None = None,
    ) -> bytes:
        """
        Send tokens to address.

        :param to:
        :param amount:
        :param erc20_address:
        :param private_key:
        :param nonce:
        :param gas_price:
        :param gas:
        :return: tx_hash
        """
        erc20 = get_erc20_contract(self.w3, erc20_address)
        account = Account.from_key(private_key)
        tx_options: TxParams = {"from": account.address}
        if nonce:
            tx_options["nonce"] = Nonce(nonce)
        if gas_price:
            tx_options["gasPrice"] = Wei(gas_price)
        if gas:
            tx_options["gas"] = Wei(gas)

        tx = erc20.functions.transfer(to, amount).build_transaction(tx_options)
        return self.ethereum_client.send_unsigned_transaction(
            tx, private_key=private_key
        )


class Erc721Manager(EthereumClientManager):
    # keccak('Transfer(address,address,uint256)')
    # ddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef
    TRANSFER_TOPIC = Erc20Manager.TRANSFER_TOPIC

    def get_balance(
        self, address: ChecksumAddress, token_address: ChecksumAddress
    ) -> int:
        """
        Get balance of address for `erc20_address`.

        :param address: owner address
        :param token_address: erc721 token address
        :return: balance
        """
        return (
            get_erc721_contract(self.w3, token_address)
            .functions.balanceOf(address)
            .call()
        )

    def get_balances(
        self, address: ChecksumAddress, token_addresses: Sequence[ChecksumAddress]
    ) -> list[TokenBalance]:
        """
        Get balances for tokens for an `address`.

        If there's a problem with a token_address `0` will be returned for balance.

        :param address: Owner address checksummed
        :param token_addresses: token addresses to check
        :return:
        """
        function = get_erc721_contract(self.ethereum_client.w3).functions.balanceOf(
            address
        )
        balances = self.ethereum_client.batch_call_same_function(
            function,
            token_addresses,
            raise_exception=False,
        )
        return self._build_token_balances(token_addresses, balances)

    @staticmethod
    def _build_token_balances(
        token_addresses: Sequence[ChecksumAddress], balances: Sequence[Any]
    ) -> list[TokenBalance]:
        """Build ``TokenBalance`` list from raw balances (pure, shared with async)."""
        return [
            TokenBalance(token_address, balance if isinstance(balance, int) else 0)
            for (token_address, balance) in zip(token_addresses, balances, strict=False)
        ]

    def _build_token_id_functions(
        self,
        fn_name: str,
        token_addresses_with_token_ids: Sequence[tuple[ChecksumAddress, int]],
    ) -> list[ContractFunction]:
        """Build the ``ownerOf``/``tokenURI`` contract functions (pure, shared with async)."""
        return [
            getattr(
                get_erc721_contract(self.ethereum_client.w3, token_address).functions,
                fn_name,
            )(token_id)
            for token_address, token_id in token_addresses_with_token_ids
        ]

    def get_info(self, token_address: ChecksumAddress) -> Erc721Info:
        """
        Get erc721 information (`name`, `symbol`).

        Use batching to get all info in the same request.

        :param token_address:
        :return: Erc721Info
        """
        erc721_contract = get_erc721_contract(self.w3, token_address)
        try:
            name, symbol = cast(
                list[str],
                self.ethereum_client.batch_call(
                    [
                        erc721_contract.functions.name(),
                        erc721_contract.functions.symbol(),
                    ]
                ),
            )
            return Erc721Info(name, symbol)
        except (DecodingError, ValueError) as exc:  # Not all the ERC721 have metadata
            raise InvalidERC721Info from exc

    def get_owners(
        self, token_addresses_with_token_ids: Sequence[tuple[ChecksumAddress, int]]
    ) -> list[ChecksumAddress | None]:
        """
        Get the owners of erc721 tokens.

        :param token_addresses_with_token_ids: Tuple(token_address: str, token_id: int)
        :return: List of owner addresses, `None` if not found
        """
        functions = self._build_token_id_functions(
            "ownerOf", token_addresses_with_token_ids
        )
        return self._format_owners(
            self.ethereum_client.batch_call(functions, raise_exception=False)
        )

    @staticmethod
    def _format_owners(results: Sequence[Any]) -> list[ChecksumAddress | None]:
        return [
            (
                ChecksumAddress(HexAddress(HexStr(owner)))
                if isinstance(owner, str)
                else None
            )
            for owner in results
        ]

    def get_token_uris(
        self, token_addresses_with_token_ids: Sequence[tuple[ChecksumAddress, int]]
    ) -> list[str | None]:
        """
        Get the token uris of erc721 tokens.

        :param token_addresses_with_token_ids: Tuple(token_address: str, token_id: int)
        :return: List of token_uris, `None` if not found
        """
        functions = self._build_token_id_functions(
            "tokenURI", token_addresses_with_token_ids
        )
        return self._format_token_uris(
            self.ethereum_client.batch_call(functions, raise_exception=False)
        )

    @staticmethod
    def _format_token_uris(results: Sequence[Any]) -> list[str | None]:
        return [
            token_uri if isinstance(token_uri, str) else None for token_uri in results
        ]


class TracingManager(EthereumClientManager):
    def filter_out_errored_traces(
        self, internal_txs: Sequence[dict[str, Any]]
    ) -> Sequence[dict[str, Any]]:
        """
        Filter out errored transactions.

        These are traces that are errored or that have an errored parent.

        :param internal_txs: Traces for the SAME ethereum tx, sorted ascending by `trace_address`
            `sorted(t, key = lambda i: i['traceAddress'])`. It's the default output from methods returning `traces` like
            `trace_block` or `trace_transaction`
        :return: List of not errored traces
        """
        new_list = []
        errored_trace_address: list[int] | None = None
        for internal_tx in internal_txs:
            trace_address = internal_tx["traceAddress"]
            # Check the subtree first, so an errored trace inside an errored trace
            # does not replace the outer one and the outer subtree is fully dropped
            if (
                errored_trace_address is not None
                and trace_address[: len(errored_trace_address)] == errored_trace_address
            ):
                continue
            if internal_tx.get("error") is not None:
                errored_trace_address = trace_address
                continue
            new_list.append(internal_tx)
        return new_list

    def get_previous_trace(
        self,
        tx_hash: EthereumHash,
        trace_address: Sequence[int],
        number_traces: int = 1,
        skip_delegate_calls: bool = False,
    ) -> dict[str, Any] | None:
        """
        Get the parent trace of a trace.

        :param tx_hash:
        :param trace_address:
        :param number_traces: Number of traces to skip, by default get the immediately previous one
        :param skip_delegate_calls: If True filter out delegate calls
        :return: Parent trace for a trace
        :raises Web3RPCError: If tracing is not supported
        :raises TraceNotFound: If the node does not know the tx
        """
        if len(trace_address) < number_traces:
            return None
        return self._select_previous_trace(
            self.trace_transaction(tx_hash),
            trace_address,
            number_traces,
            skip_delegate_calls,
        )

    @staticmethod
    def _select_previous_trace(
        traces: Sequence[FilterTrace],
        trace_address: Sequence[int],
        number_traces: int = 1,
        skip_delegate_calls: bool = False,
    ) -> dict[str, Any] | None:
        """Pure selection logic shared with the async client."""
        trace_address = trace_address[:-number_traces]
        for trace in reversed(list(traces)):
            if trace_address == trace["traceAddress"]:
                if (
                    skip_delegate_calls
                    and trace["action"].get("callType") == "delegatecall"
                ):
                    trace_address = trace_address[:-1]
                else:
                    return trace
        return None

    def get_next_traces(
        self,
        tx_hash: EthereumHash,
        trace_address: Sequence[int],
        remove_delegate_calls: bool = False,
        remove_calls: bool = False,
    ) -> list[FilterTrace]:
        """
        Get the children of a trace.

        :param tx_hash:
        :param trace_address:
        :param remove_delegate_calls: If True remove delegate calls from result
        :param remove_calls: If True remove calls from result
        :return: Children for a trace, E.g. if address is [0, 1] and number_traces = 1, it will return [0, 1, x]
        :raises Web3RPCError: If tracing is not supported
        :raises TraceNotFound: If the node does not know the tx
        """
        return self._select_next_traces(
            self.trace_transaction(tx_hash),
            trace_address,
            remove_delegate_calls,
            remove_calls,
        )

    @staticmethod
    def _select_next_traces(
        all_traces: Sequence[FilterTrace],
        trace_address: Sequence[int],
        remove_delegate_calls: bool = False,
        remove_calls: bool = False,
    ) -> list[FilterTrace]:
        """Pure selection logic shared with the async client."""
        trace_address_len = len(trace_address)
        traces: list[FilterTrace] = []
        for trace in all_traces:
            if (
                trace_address_len + 1 == len(trace["traceAddress"])
                and trace_address == trace["traceAddress"][:-1]
            ):
                call_type = trace["action"].get("callType")
                is_removed_call = (
                    remove_delegate_calls and call_type == "delegatecall"
                ) or (remove_calls and call_type == "call")
                if not is_removed_call:
                    traces.append(trace)
        return traces

    def trace_block(self, block_identifier: BlockIdentifier) -> list[BlockTrace]:
        return self.slow_w3.tracing.trace_block(block_identifier)  # type: ignore[attr-defined]

    def trace_blocks(
        self, block_identifiers: Sequence[BlockIdentifier]
    ) -> list[list[BlockTrace]]:
        if not block_identifiers:
            return []
        payload = build_jsonrpc_batch_payload(
            [
                (
                    "trace_block",
                    [hex(b) if isinstance(b, int) else b],
                )
                for b in block_identifiers
            ]
        )
        results = self.ethereum_client.raw_batch_request(payload)
        return [trace_list_result_formatter(block_traces) for block_traces in results]  # type: ignore[arg-type]

    def trace_transaction(self, tx_hash: EthereumHash) -> list[FilterTrace]:
        """
        Get the traces of a tx.

        :param tx_hash:
        :return: List of internal txs for `tx_hash`
        :raises TraceNotFound: If the node does not know the tx
        """
        return format_tx_traces(
            tx_hash,
            self.slow_w3.manager.request_blocking(
                RPC.trace_transaction, [to_0x_hex_str(HexBytes(tx_hash))]
            ),
        )

    def trace_transactions(
        self, tx_hashes: Sequence[EthereumHash]
    ) -> list[list[FilterTrace]]:
        """
        Get the traces of multiple txs.

        :param tx_hashes:
        :return: For every `tx_hash` a list of internal txs (in the same order as the `tx_hashes` were provided)
        :raises TraceNotFound: If the node does not know one of the txs
        """
        if not tx_hashes:
            return []
        payload = build_jsonrpc_batch_payload(
            [
                ("trace_transaction", [to_0x_hex_str(HexBytes(tx_hash))])
                for tx_hash in tx_hashes
            ]
        )
        results = self.ethereum_client.raw_batch_request(payload)
        return [
            format_tx_traces(tx_hash, tx_traces)
            for tx_hash, tx_traces in zip(tx_hashes, results, strict=True)
        ]

    def trace_filter(
        self,
        from_block: int = 1,
        to_block: int | None = None,
        from_address: Sequence[ChecksumAddress] | None = None,
        to_address: Sequence[ChecksumAddress] | None = None,
        after: int | None = None,
        count: int | None = None,
    ) -> list[FilterTrace]:
        """
        Get events using ``trace_filter`` method.

        :param from_block: Quantity or Tag - (optional) From this block. `0` is not working, it needs to be `>= 1`
        :param to_block: Quantity or Tag - (optional) To this block.
        :param from_address: Array - (optional) Sent from these addresses.
        :param to_address: Address - (optional) Sent to these addresses.
        :param after: Quantity - (optional) The offset trace number
        :param count: Quantity - (optional) Integer number of traces to display in a batch.
        :return:

        .. code-block:: python

            [
                {
                    "action": {
                        "callType": "call",
                        "from": "0x32be343b94f860124dc4fee278fdcbd38c102d88",
                        "gas": "0x4c40d",
                        "input": "0x",
                        "to": "0x8bbb73bcb5d553b5a556358d27625323fd781d37",
                        "value": "0x3f0650ec47fd240000"
                    },
                    "blockHash": "0x86df301bcdd8248d982dbf039f09faf792684e1aeee99d5b58b77d620008b80f",
                    "blockNumber": 3068183,
                    "result": {
                        "gasUsed": "0x0",
                        "output": "0x"
                    },
                    "subtraces": 0,
                    "traceAddress": [],
                    "transactionHash": "0x3321a7708b1083130bd78da0d62ead9f6683033231617c9d268e2c7e3fa6c104",
                    "transactionPosition": 3,
                    "type": "call"
                },
                {
                    "action": {
                        "from": "0x3b169a0fb55ea0b6bafe54c272b1fe4983742bf7",
                        "gas": "0x49b0b",
                        "init": "0x608060405234801561001057600080fd5b5060405161060a38038061060a833981018060405281019080805190602001909291908051820192919060200180519060200190929190805190602001909291908051906020019092919050505084848160008173ffffffffffffffffffffffffffffffffffffffff1614151515610116576040517f08c379a00000000000000000000000000000000000000000000000000000000081526004018080602001828103825260248152602001807f496e76616c6964206d617374657220636f707920616464726573732070726f7681526020017f696465640000000000000000000000000000000000000000000000000000000081525060400191505060405180910390fd5b806000806101000a81548173ffffffffffffffffffffffffffffffffffffffff021916908373ffffffffffffffffffffffffffffffffffffffff160217905550506000815111156101a35773ffffffffffffffffffffffffffffffffffffffff60005416600080835160208501846127105a03f46040513d6000823e600082141561019f573d81fd5b5050505b5050600081111561036d57600073ffffffffffffffffffffffffffffffffffffffff168273ffffffffffffffffffffffffffffffffffffffff1614156102b7578273ffffffffffffffffffffffffffffffffffffffff166108fc829081150290604051600060405180830381858888f1935050505015156102b2576040517f08c379a00000000000000000000000000000000000000000000000000000000081526004018080602001828103825260268152602001807f436f756c64206e6f74207061792073616665206372656174696f6e207769746881526020017f206574686572000000000000000000000000000000000000000000000000000081525060400191505060405180910390fd5b61036c565b6102d1828483610377640100000000026401000000009004565b151561036b576040517f08c379a00000000000000000000000000000000000000000000000000000000081526004018080602001828103825260268152602001807f436f756c64206e6f74207061792073616665206372656174696f6e207769746881526020017f20746f6b656e000000000000000000000000000000000000000000000000000081525060400191505060405180910390fd5b5b5b5050505050610490565b600060608383604051602401808373ffffffffffffffffffffffffffffffffffffffff1673ffffffffffffffffffffffffffffffffffffffff168152602001828152602001925050506040516020818303038152906040527fa9059cbb000000000000000000000000000000000000000000000000000000007bffffffffffffffffffffffffffffffffffffffffffffffffffffffff19166020820180517bffffffffffffffffffffffffffffffffffffffffffffffffffffffff838183161783525050505090506000808251602084016000896127105a03f16040513d6000823e3d60008114610473576020811461047b5760009450610485565b829450610485565b8151158315171594505b505050509392505050565b61016b8061049f6000396000f30060806040526004361061004c576000357c0100000000000000000000000000000000000000000000000000000000900463ffffffff1680634555d5c91461008b5780635c60da1b146100b6575b73ffffffffffffffffffffffffffffffffffffffff600054163660008037600080366000845af43d6000803e6000811415610086573d6000fd5b3d6000f35b34801561009757600080fd5b506100a061010d565b6040518082815260200191505060405180910390f35b3480156100c257600080fd5b506100cb610116565b604051808273ffffffffffffffffffffffffffffffffffffffff1673ffffffffffffffffffffffffffffffffffffffff16815260200191505060405180910390f35b60006002905090565b60008060009054906101000a900473ffffffffffffffffffffffffffffffffffffffff169050905600a165627a7a7230582007fffd557dfc8c4d2fdf56ba6381a6ce5b65b6260e1492d87f26c6d4f1d0410800290000000000000000000000008942595a2dc5181df0465af0d7be08c8f23c93af00000000000000000000000000000000000000000000000000000000000000a0000000000000000000000000d9e09beaeb338d81a7c5688358df0071d498811500000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000001b15f91a8c35300000000000000000000000000000000000000000000000000000000000001640ec78d9e00000000000000000000000000000000000000000000000000000000000000800000000000000000000000000000000000000000000000000000000000000002000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000001200000000000000000000000000000000000000000000000000000000000000004000000000000000000000000f763ea5fbb191d47dc4b083dcdc3cdfb586468f8000000000000000000000000ad25c9717d04c0a12086a1d352c1ccf4bf5fcbf80000000000000000000000000da7155692446c80a4e7ad72018e586f20fa3bfe000000000000000000000000bce0cc48ce44e0ac9ee38df4d586afbacef191fa0000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000",
                        "value": "0x0"
                    },
                    "blockHash": "0x03f9f64dfeb7807b5df608e6957dd4d521fd71685aac5533451d27f0abe03660",
                    "blockNumber": 3793534,
                    "result": {
                        "address": "0x61a7cc907c47c133d5ff5b685407201951fcbd08",
                        "code": "0x60806040526004361061004c576000357c0100000000000000000000000000000000000000000000000000000000900463ffffffff1680634555d5c91461008b5780635c60da1b146100b6575b73ffffffffffffffffffffffffffffffffffffffff600054163660008037600080366000845af43d6000803e6000811415610086573d6000fd5b3d6000f35b34801561009757600080fd5b506100a061010d565b6040518082815260200191505060405180910390f35b3480156100c257600080fd5b506100cb610116565b604051808273ffffffffffffffffffffffffffffffffffffffff1673ffffffffffffffffffffffffffffffffffffffff16815260200191505060405180910390f35b60006002905090565b60008060009054906101000a900473ffffffffffffffffffffffffffffffffffffffff169050905600a165627a7a7230582007fffd557dfc8c4d2fdf56ba6381a6ce5b65b6260e1492d87f26c6d4f1d041080029",
                        "gasUsed": "0x4683f"
                    },
                    "subtraces": 2,
                    "traceAddress": [],
                    "transactionHash": "0x6c7e8f8778d33d81b29c4bd7526ee50a4cea340d69eed6c89ada4e6fab731789",
                    "transactionPosition": 1,
                    "type": "create"
                },
                {
                    'action': {
                        'address': '0x4440adafbc6c4e45c299451c0eedc7c8b98c14ac',
                        'balance': '0x0',
                        'refundAddress': '0x0000000000000000000000000000000000000000'
                    },
                    'blockHash': '0x8512d367492371edf44ebcbbbd935bc434946dddc2b126cb558df5906012186c',
                    'blockNumber': 7829689,
                    'result': None,
                    'subtraces': 0,
                    'traceAddress': [0, 0, 0, 0, 0, 0],
                    'transactionHash': '0x5f7af6aa390f9f8dd79ee692c37cbde76bb7869768b1bac438b6d176c94f637d',
                    'transactionPosition': 35,
                    'type': 'suicide'
                }
            ]
        """
        parameters = self._build_trace_filter_params(
            from_block, to_block, from_address, to_address, after, count
        )
        return self.slow_w3.tracing.trace_filter(parameters)  # type: ignore[attr-defined]

    @staticmethod
    def _build_trace_filter_params(
        from_block: int = 1,
        to_block: int | None = None,
        from_address: Sequence[ChecksumAddress] | None = None,
        to_address: Sequence[ChecksumAddress] | None = None,
        after: int | None = None,
        count: int | None = None,
    ) -> TraceFilterParams:
        assert from_address or to_address, (
            "You must provide at least `from_address` or `to_address`"
        )
        parameters: TraceFilterParams = {}
        if after:
            parameters["after"] = after
        if count:
            parameters["count"] = count
        if from_block:
            parameters["fromBlock"] = HexStr(f"0x{from_block:x}")
        if to_block:
            parameters["toBlock"] = HexStr(f"0x{to_block:x}")
        if from_address:
            parameters["fromAddress"] = from_address
        if to_address:
            parameters["toAddress"] = to_address
        return parameters


class EthereumClient:
    """
    Manage ethereum operations.

    Uses web3 for the most part, but some other stuff is implemented from scratch.
    Note: If you want to use `pending` state with `Parity`, it must be run with `--pruning=archive` or `--force-sealing`
    """

    NULL_ADDRESS = NULL_ADDRESS

    def __init__(
        self,
        ethereum_node_url: URI = DEFAULT_ETHEREUM_NODE_URL,
        provider_timeout: int = 15,
        slow_provider_timeout: int = 60,
        retry_count: int = 1,
        use_request_caching: bool = True,
        batch_request_max_size: int = 500,
        ccip_read_enabled: bool = False,
    ):
        """
        Build the client.

        :param ethereum_node_url: Ethereum RPC uri
        :param provider_timeout: Timeout for regular RPC queries
        :param slow_provider_timeout: Timeout for slow (tracing, logs...) and custom RPC queries
        :param retry_count: Retry count for failed requests
        :param use_request_caching: Use web3 request caching https://web3py.readthedocs.io/en/latest/internals.html#request-caching
        :param batch_request_max_size: Max size for JSON RPC Batch requests. Some providers have a limitation on 500
        :param ccip_read_enabled: Allow CCIP-Read (ERC-3668) offchain lookups on
            ``eth_call``. A queried contract can then drive outbound HTTP requests from
            this process, so only enable it when every contract queried is trusted

        Constructing the client performs no network I/O, the RPC is first contacted
        when a method requiring it is called.
        """
        # Per-instance cache for values that never change (chainId, client version...).
        # Using an instance dict instead of ``functools.cache`` avoids keeping every
        # client instance alive for the process lifetime (cache held a strong ref to `self`).
        self._cache: dict[str, Any] = {}
        self.http_session = prepare_http_session(1, 100, retry_count=retry_count)
        self.ethereum_node_url: str = ethereum_node_url
        self.timeout = provider_timeout
        self.slow_timeout = slow_provider_timeout
        self.use_request_caching = use_request_caching
        self.ccip_read_enabled = ccip_read_enabled

        self.w3_provider = HTTPProvider(
            self.ethereum_node_url,
            cache_allowed_requests=use_request_caching,
            request_kwargs={"timeout": provider_timeout},
            session=self.http_session,
        )
        self.w3_slow_provider = HTTPProvider(
            self.ethereum_node_url,
            cache_allowed_requests=use_request_caching,
            request_kwargs={"timeout": slow_provider_timeout},
            session=self.http_session,
        )
        self.w3: Web3 = Web3(self.w3_provider)
        self.slow_w3: Web3 = Web3(self.w3_slow_provider)

        self._adjust_w3(self.w3, self.slow_w3)

        self.erc20: Erc20Manager = Erc20Manager(self)
        self.erc721: Erc721Manager = Erc721Manager(self)
        self.tracing: TracingManager = TracingManager(self)
        self.batch_call_manager: BatchCallManager = BatchCallManager(self)
        self.batch_request_max_size = batch_request_max_size

    def _adjust_w3(self, *w3s: Web3 | AsyncWeb3) -> None:
        """
        Apply this client's settings to every ``Web3`` instance it builds.

        Settings:

        - Remove ``attrdict`` middleware: don't spend resources converting
          dictionaries to attribute dictionaries.
        - Inject ``ExtraDataToPOAMiddleware``: required for PoA-based chains like
          Polygon or BNB Chain. It's always injected to avoid a blocking
          ``eth_chainId`` call during ``__init__`` just to detect the network.
          On Mainnet its only effect is that block responses expose
          ``proofOfAuthorityData`` instead of ``extraData``.
        - Set CCIP-Read (ERC-3668) on the provider: whether ``eth_call`` follows an
          offchain url embedded in a contract revert.
        """
        for w3 in w3s:
            w3.middleware_onion.remove("attrdict")
            w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)
            w3.provider.global_ccip_read_enabled = self.ccip_read_enabled

    def __str__(self):
        return f"EthereumClient for url={self.ethereum_node_url}"

    def __del__(self):
        if getattr(self, "http_session", None):
            self.http_session.close()

    def raw_batch_request(
        self, payload: Sequence[dict[str, Any]], batch_size: int | None = None
    ) -> Iterable[dict[str, Any] | None | list[dict[str, Any]]]:
        """
        Perform a raw batch JSON RPC call.

        :param payload: Batch request payload. Make sure all provided `ids` inside the payload are different
        :param batch_size: If `payload` length is bigger than size, it will be split into smaller chunks before
            sending to the server
        :return:
        :raises EthereumClientConnectionException: If the node cannot be reached
        :raises ValueError: If the node answers with a non ok status or an invalid batch
            response
        """
        batch_size = batch_size or self.batch_request_max_size

        for payload_chunk in chunks(payload, batch_size):
            with wrap_http_exceptions(
                self.ethereum_node_url, EthereumClientConnectionException
            ):
                response = self.http_session.post(
                    self.ethereum_node_url,
                    json=payload_chunk,
                    timeout=self.slow_timeout,
                )

                if not response.ok:
                    logger.error(
                        "Problem doing raw batch request with payload=%s status_code=%d result=%s",
                        payload_chunk,
                        response.status_code,
                        response.content,
                    )
                    raise ValueError(f"Batch request error: {response.content!r}")

                results = response.json()

            yield from process_raw_batch_results(results, payload_chunk)

    def clear_cache(self) -> None:
        """
        Clear the per-instance cache.

        It holds the chainId, client version, EIP1559 support...
        """
        self._cache.clear()

    @property
    def current_block_number(self):
        return self.w3.eth.block_number

    def get_chain_id(self) -> int:
        """
        Get the chain id.

        :return: ChainId returned by the RPC `eth_chainId` method. It should never change, so it's cached.
        """
        if "chain_id" not in self._cache:
            self._cache["chain_id"] = int(self.w3.eth.chain_id)
        return self._cache["chain_id"]

    def get_client_version(self) -> str:
        """Return the RPC version information."""
        if "client_version" not in self._cache:
            self._cache["client_version"] = self.w3.client_version
        return self._cache["client_version"]

    def get_network(self) -> EthereumNetwork:
        """
        Get network name based on the chainId.

        This method is not cached as the method for getting the `chainId` already is.

        :return: EthereumNetwork based on the chainId. If network is not
            on our list, `EthereumNetwork.UNKNOWN` is returned
        """
        return EthereumNetwork(self.get_chain_id())

    def get_singleton_factory_address(self) -> ChecksumAddress | None:
        """
        Get singleton factory address if available.

        Try the singleton managed by Safe by default unless
        SAFE_SINGLETON_FACTORY_ADDRESS environment variable is defined.

        More info: https://github.com/safe-global/safe-singleton-factory

        :return: Get singleton factory address if available
        """
        if "singleton_factory_address" not in self._cache:
            address = os.environ.get(
                "SAFE_SINGLETON_FACTORY_ADDRESS", SAFE_SINGLETON_FACTORY_ADDRESS
            )
            address_checksum = ChecksumAddress(HexAddress(HexStr(address)))
            self._cache["singleton_factory_address"] = (
                address_checksum if self.is_contract(address_checksum) else None
            )
        return self._cache["singleton_factory_address"]

    def is_eip1559_supported(self) -> bool:
        """Return `True` if EIP1559 is supported by the node, `False` otherwise."""
        if "is_eip1559_supported" not in self._cache:
            try:
                self.w3.eth.fee_history(1, "latest", reward_percentiles=[50])
                self._cache["is_eip1559_supported"] = True
            except (Web3Exception, ValueError):
                self._cache["is_eip1559_supported"] = False
        return self._cache["is_eip1559_supported"]

    @cached_property
    def multicall(self) -> Optional["Multicall"]:  # type: ignore # noqa: F821
        from .multicall import Multicall  # noqa: PLC0415

        try:
            return Multicall(self)
        except EthereumNetworkNotSupported:
            logger.warning("Multicall not supported for this network")
            return None

    def batch_call(
        self,
        contract_functions: Iterable[ContractFunction],
        from_address: ChecksumAddress | None = None,
        raise_exception: bool = True,
        force_batch_call: bool = False,
        block_identifier: BlockIdentifier | None = "latest",
    ) -> list[bytes | Any | None]:
        """
        Call multiple functions.

        ``Multicall`` contract by MakerDAO will be used by default if available.

        :param contract_functions:
        :param from_address: Only available when ``Multicall`` is not used
        :param raise_exception: If ``True``, raise ``BatchCallException`` if one of the calls fails
        :param force_batch_call: If ``True``, ignore multicall and always use batch calls to get the
            result (less optimal). If ``False``, more optimal way will be tried.
        :param block_identifier:
        :return: List of elements decoded to their types, ``None`` if they cannot be decoded and
            bytes if a revert error is returned and ``raise_exception=False``
        :raises: BatchCallException
        """
        if self.multicall and not force_batch_call:  # Multicall is more optimal
            return [
                result.return_data_decoded
                for result in self.multicall.try_aggregate(
                    contract_functions,
                    require_success=raise_exception,
                    block_identifier=block_identifier,
                )
            ]
        else:
            return self.batch_call_manager.batch_call(
                contract_functions,
                from_address=from_address,
                raise_exception=raise_exception,
                block_identifier=block_identifier,
            )

    def batch_call_same_function(
        self,
        contract_function: ContractFunction,
        contract_addresses: Sequence[ChecksumAddress],
        from_address: ChecksumAddress | None = None,
        raise_exception: bool = True,
        force_batch_call: bool = False,
        block_identifier: BlockIdentifier | None = "latest",
    ) -> list[bytes | Any | None]:
        """
        Call the same function in multiple contracts.

        Way more optimal than using ``batch_call`` generating multiple
        ``ContractFunction`` objects.

        :param contract_function:
        :param contract_addresses:
        :param from_address: Only available when ``Multicall`` is not used
        :param raise_exception: If ``True``, raise ``BatchCallException`` if one of the calls fails
        :param force_batch_call: If ``True``, ignore multicall and always use batch calls to get the
            result (less optimal). If ``False``, more optimal way will be tried.
        :param block_identifier:
        :return: List of elements decoded to the same type, ``None`` if they cannot be decoded and
            bytes if a revert error is returned and ``raise_exception=False``
        :raises: BatchCallException
        """
        if self.multicall and not force_batch_call:  # Multicall is more optimal
            return [
                result.return_data_decoded
                for result in self.multicall.try_aggregate_same_function(
                    contract_function,
                    contract_addresses,
                    require_success=raise_exception,
                    block_identifier=block_identifier,
                )
            ]
        else:
            return self.batch_call_manager.batch_call_same_function(
                contract_function,
                contract_addresses,
                from_address=from_address,
                raise_exception=raise_exception,
                block_identifier=block_identifier,
            )

    def deploy_and_initialize_contract(
        self,
        deployer_account: LocalAccount,
        constructor_data: bytes | HexStr,
        initializer_data: bytes | HexStr | None = None,
        check_receipt: bool = True,
        deterministic: bool = True,
    ) -> EthereumTxSent:
        """
        Deploy a contract and initialize it.

        :param deployer_account:
        :param constructor_data:
        :param initializer_data:
        :param check_receipt:
        :param deterministic: Use Safe singleton factory for CREATE2 deterministic deployment
        :return:
        :raises ValueError: No contract was deployed/initialized
        """
        contract_address: ChecksumAddress | None = None
        assert constructor_data or initializer_data, (
            "At least constructor_data or initializer_data must be provided"
        )
        tx_hash: HexBytes | None = None
        tx: TxParams | None = None
        for data_to_send in (constructor_data, initializer_data):
            # Because initializer_data is not mandatory
            if data_to_send:
                data = HexBytes(data_to_send)
                tx = {
                    "from": deployer_account.address,
                    "data": data,
                    "gasPrice": self.w3.eth.gas_price,
                    "value": Wei(0),
                    "to": contract_address if contract_address else "",
                    "chainId": self.get_chain_id(),
                    "nonce": self.get_nonce_for_account(deployer_account.address),
                }
                if not contract_address:
                    if deterministic and (
                        singleton_factory_address
                        := self.get_singleton_factory_address()
                    ):
                        salt = HexBytes("0" * 64)
                        tx["data"] = (
                            salt + data
                        )  # Add 32 bytes salt for singleton factory
                        tx["to"] = singleton_factory_address
                        contract_address = mk_contract_address_2(
                            singleton_factory_address, salt, data
                        )
                        if self.is_contract(contract_address):
                            raise ContractAlreadyDeployed(
                                f"Contract {contract_address} already deployed",
                                contract_address,
                            )
                    else:
                        contract_address = mk_contract_address(tx["from"], tx["nonce"])

                tx["gas"] = self.w3.eth.estimate_gas(tx)
                tx_hash = self.send_unsigned_transaction(
                    tx, private_key=to_0x_hex_str(deployer_account.key)
                )
                if check_receipt:
                    tx_receipt = self.get_transaction_receipt(
                        Hash32(tx_hash), timeout=60
                    )
                    assert tx_receipt
                    assert tx_receipt["status"]

        if tx_hash is not None and tx is not None:
            return EthereumTxSent(tx_hash, tx, contract_address)
        raise ValueError("No contract was deployed/initialized")

    def get_nonce_for_account(
        self,
        address: ChecksumAddress,
        block_identifier: BlockIdentifier | None = "latest",
    ):
        """
        Get nonce for account.

        `getTransactionCount` is the only method for what `pending` is currently working
        (Geth and Parity).

        :param address:
        :param block_identifier:
        :return:
        """
        return self.w3.eth.get_transaction_count(
            address, block_identifier=block_identifier
        )

    def estimate_gas(
        self,
        to: str,
        from_: str | None = None,
        value: int | None = None,
        data: EthereumData | None = None,
        gas: int | None = None,
        gas_price: int | None = None,
        block_identifier: BlockIdentifier | None = None,
    ) -> int:
        """
        Estimate gas calling `eth_estimateGas`.

        :param from_:
        :param to:
        :param value:
        :param data:
        :param gas:
        :param gas_price:
        :param block_identifier: Be careful, `Geth` does not support `pending` when estimating
        :return: Amount of gas needed for transaction
        :raises: ValueError
        """
        tx: TxParams = {"to": to}
        if from_:
            tx["from"] = from_
        if value:
            tx["value"] = Wei(value)
        if data:
            tx["data"] = data
        if gas:
            tx["gas"] = gas
        if gas_price:
            tx["gasPrice"] = Wei(gas_price)
        try:
            return self.w3.eth.estimate_gas(tx, block_identifier=block_identifier)
        except (Web3Exception, ValueError):
            if (
                block_identifier is not None
            ):  # Geth does not support setting `block_identifier`
                return self.w3.eth.estimate_gas(tx, block_identifier=None)
            else:
                raise

    @staticmethod
    def estimate_data_gas(data: bytes):
        """
        Estimate gas costs only for "storage" of the ``data`` bytes provided.

        :param data:
        :return:
        """
        if isinstance(data, str):
            data = HexBytes(data)

        zero_bytes = data.count(0)
        non_zero_bytes = len(data) - zero_bytes
        return (
            zero_bytes * GAS_CALL_DATA_ZERO_BYTE + non_zero_bytes * GAS_CALL_DATA_BYTE
        )

    def estimate_fee_eip1559(
        self, tx_speed: TxSpeed = TxSpeed.NORMAL
    ) -> tuple[int, int]:
        """
        Estimate the EIP1559 fees.

        Check https://github.com/ethereum/execution-apis/blob/main/src/eth/fee_market.json#L15

        :return: Tuple[BaseFeePerGas, MaxPriorityFeePerGas]
        :raises: ValueError if not supported on the network
        """
        percentile = self._tx_speed_percentile(tx_speed)
        result = self.w3.eth.fee_history(1, "latest", reward_percentiles=[percentile])
        return self._parse_fee_history(result)

    # Reward percentile per transaction speed for `eth_feeHistory`
    _TX_SPEED_PERCENTILE: ClassVar[dict[TxSpeed, int]] = {
        TxSpeed.SLOWEST: 0,
        TxSpeed.VERY_SLOW: 10,
        TxSpeed.SLOW: 25,
        TxSpeed.NORMAL: 50,
        TxSpeed.FAST: 75,
        TxSpeed.VERY_FAST: 90,
        TxSpeed.FASTEST: 100,
    }

    @classmethod
    def _tx_speed_percentile(cls, tx_speed: TxSpeed) -> int:
        return cls._TX_SPEED_PERCENTILE.get(tx_speed, 50)

    @staticmethod
    def _parse_fee_history(result: Any) -> tuple[int, int]:
        # Get next block `base_fee_per_gas`
        base_fee_per_gas = result["baseFeePerGas"][-1]
        max_priority_fee_per_gas = result["reward"][0][0]
        return base_fee_per_gas, max_priority_fee_per_gas

    def set_eip1559_fees(
        self, tx: TxParams, tx_speed: TxSpeed = TxSpeed.NORMAL
    ) -> TxParams:
        """
        Set the EIP1559 fees in a copy of ``tx``.

        :return: TxParams in EIP1559 format
        :raises: ValueError if EIP1559 not supported
        """
        base_fee_per_gas, max_priority_fee_per_gas = self.estimate_fee_eip1559(tx_speed)
        tx = TxParams(**tx)  # Don't modify provided tx
        if "gasPrice" in tx:
            del tx["gasPrice"]

        if "chainId" not in tx:
            tx["chainId"] = self.get_chain_id()

        tx["maxPriorityFeePerGas"] = Wei(max_priority_fee_per_gas)
        # Double the base fee, like web3.py, so the tx is not rejected if the base fee
        # rises before it is mined (up to 12.5% per block). Only the actual base fee is
        # charged, so this does not increase the cost
        tx["maxFeePerGas"] = Wei(2 * base_fee_per_gas + max_priority_fee_per_gas)
        return tx

    def get_balance(
        self,
        address: ChecksumAddress,
        block_identifier: BlockIdentifier | None = None,
    ):
        return self.w3.eth.get_balance(address, block_identifier)

    def get_transaction(self, tx_hash: EthereumHash) -> TxData | None:
        try:
            return self.w3.eth.get_transaction(tx_hash)
        except TransactionNotFound:
            return None

    def get_transactions(
        self, tx_hashes: Sequence[EthereumHash]
    ) -> list[TxData | None]:
        if not tx_hashes:
            return []
        payload = build_jsonrpc_batch_payload(
            [
                ("eth_getTransactionByHash", [to_0x_hex_str(HexBytes(tx_hash))])
                for tx_hash in tx_hashes
            ]
        )
        return self._format_transactions(self.raw_batch_request(payload))

    @staticmethod
    def _format_transactions(results: Iterable[Any]) -> list[TxData | None]:
        return [
            transaction_result_formatter(raw_tx) if raw_tx else None
            for raw_tx in results
        ]

    def get_transaction_receipt(
        self, tx_hash: EthereumHash, timeout=None
    ) -> TxReceipt | None:
        try:
            if not timeout:
                tx_receipt = self.w3.eth.get_transaction_receipt(tx_hash)
            else:
                try:
                    tx_receipt = self.w3.eth.wait_for_transaction_receipt(
                        tx_hash, timeout=timeout
                    )
                except TimeExhausted:
                    return None

            # Parity returns tx_receipt even is tx is still pending, so we check `blockNumber` is not None
            return (
                tx_receipt
                if tx_receipt and tx_receipt["blockNumber"] is not None
                else None
            )
        except TransactionNotFound:
            return None

    def get_transaction_receipts(
        self, tx_hashes: Sequence[EthereumData]
    ) -> list[TxReceipt | None]:
        if not tx_hashes:
            return []
        payload = build_jsonrpc_batch_payload(
            [
                ("eth_getTransactionReceipt", [to_0x_hex_str(HexBytes(tx_hash))])
                for tx_hash in tx_hashes
            ]
        )
        return self._format_receipts(self.raw_batch_request(payload))

    @staticmethod
    def _format_receipts(results: Iterable[Any]) -> list[TxReceipt | None]:
        receipts = []
        for tx_receipt in results:
            # Parity returns tx_receipt even is tx is still pending, so we check `blockNumber` is not None
            if (
                tx_receipt
                and isinstance(tx_receipt, dict)
                and tx_receipt["blockNumber"] is not None
            ):
                receipts.append(receipt_formatter(tx_receipt))
            else:
                receipts.append(None)
        return receipts

    def get_block(
        self, block_identifier: BlockIdentifier, full_transactions: bool = False
    ) -> BlockData | None:
        try:
            return self.w3.eth.get_block(
                block_identifier, full_transactions=full_transactions
            )
        except BlockNotFound:
            return None

    def _parse_block_identifier(self, block_identifier: BlockIdentifier) -> str:
        if isinstance(block_identifier, int):
            return HexStr(hex(block_identifier))
        elif isinstance(block_identifier, bytes):
            return HexStr(to_0x_hex_str(HexBytes(block_identifier)))
        return str(block_identifier)

    def get_blocks(
        self,
        block_identifiers: Iterable[BlockIdentifier],
        full_transactions: bool = False,
    ) -> list[BlockData | None]:
        if not block_identifiers:
            return []
        payload = build_jsonrpc_batch_payload(
            [
                (
                    (
                        "eth_getBlockByNumber"
                        if isinstance(block_identifier, int)
                        else "eth_getBlockByHash"
                    ),
                    [self._parse_block_identifier(block_identifier), full_transactions],
                )
                for block_identifier in block_identifiers
            ]
        )
        return self._format_blocks(self.raw_batch_request(payload))

    @staticmethod
    def _format_blocks(results: Iterable[Any]) -> list[BlockData | None]:
        blocks = []
        for raw_block in results:
            if raw_block and isinstance(raw_block, dict):
                if "extraData" in raw_block:
                    del raw_block[
                        "extraData"
                    ]  # Remove extraData, raises some problems on parsing
                blocks.append(block_result_formatter(raw_block))
            else:
                blocks.append(None)
        return blocks

    def is_contract(self, contract_address: ChecksumAddress) -> bool:
        return bool(self.w3.eth.get_code(contract_address))

    @staticmethod
    def build_tx_params(
        from_address: ChecksumAddress | None = None,
        to_address: ChecksumAddress | None = None,
        value: int | None = None,
        gas: int | None = None,
        gas_price: int | None = None,
        nonce: int | None = None,
        chain_id: int | None = None,
        tx_params: TxParams | None = None,
    ) -> TxParams:
        """
        Build tx params dictionary.

        If an existing TxParams dictionary is provided the fields will be replaced by the provided ones

        :param from_address:
        :param to_address:
        :param value:
        :param gas:
        :param gas_price:
        :param nonce:
        :param chain_id:
        :param tx_params: An existing TxParams dictionary will be replaced by the provided values
        :return:
        """
        new_tx_params: TxParams = tx_params if tx_params is not None else {}

        if from_address:
            new_tx_params["from"] = from_address

        if to_address:
            new_tx_params["to"] = to_address

        if value is not None:
            new_tx_params["value"] = Wei(value)

        if gas_price is not None:
            new_tx_params["gasPrice"] = Wei(gas_price)

        if gas is not None:
            new_tx_params["gas"] = gas

        if nonce is not None:
            new_tx_params["nonce"] = Nonce(nonce)

        if chain_id is not None:
            new_tx_params["chainId"] = chain_id

        return new_tx_params

    @tx_with_exception_handling
    def send_transaction(self, transaction_dict: TxParams) -> HexBytes:
        return self.w3.eth.send_transaction(transaction_dict)

    @tx_with_exception_handling
    def send_raw_transaction(self, raw_transaction: EthereumData) -> HexBytes:
        value_bytes = HexBytes(raw_transaction)
        return self.w3.eth.send_raw_transaction(value_bytes)

    def send_unsigned_transaction(
        self,
        tx: TxParams,
        private_key: str | None = None,
        public_key: str | None = None,
        retry: bool = False,
        block_identifier: BlockIdentifier | None = "pending",
    ) -> HexBytes:
        """
        Send a tx using an unlocked public key in the node or a private key.

        Both `public_key` and `private_key` cannot be `None`.

        :param tx:
        :param private_key:
        :param public_key:
        :param retry: Retry if a problem with nonce is found
        :param block_identifier: For nonce calculation, recommended is `pending`
        :return: tx hash
        """
        # TODO Refactor this method, it's not working well with new version of the nodes
        if private_key:
            address = Account.from_key(private_key).address
        elif public_key:
            address = public_key
        else:
            logger.error(
                "No ethereum account provided. Need a public_key or private_key"
            )
            raise ValueError(
                "Ethereum account was not configured or unlocked in the node"
            )

        if tx.get("nonce") is None:
            tx["nonce"] = self.get_nonce_for_account(
                address, block_identifier=block_identifier
            )

        number_errors = 5
        while number_errors >= 0:
            try:
                if private_key:
                    signed_tx = self.w3.eth.account.sign_transaction(
                        tx, private_key=private_key
                    )
                    logger.debug(
                        "Sending %d wei from %s to %s", tx["value"], address, tx["to"]
                    )
                    try:
                        return self.send_raw_transaction(signed_tx.raw_transaction)
                    except TransactionAlreadyImported as e:
                        # Sometimes Parity 2.2.11 fails with Transaction already imported, even if it's not, but it's
                        # processed
                        tx_hash = signed_tx.hash
                        logger.error(
                            "Transaction with tx-hash=%s already imported: %s",
                            tx_hash.hex(),
                            e,
                        )
                        return tx_hash
                elif public_key:
                    tx["from"] = address
                    return self.send_transaction(tx)
            except ReplacementTransactionUnderpriced:
                if not retry or not number_errors:
                    raise
                current_nonce = tx["nonce"]
                tx["nonce"] = max(
                    current_nonce + 1,
                    self.get_nonce_for_account(
                        address, block_identifier=block_identifier
                    ),
                )
                logger.error(
                    "Tx with nonce=%d was already sent for address=%s, retrying with nonce=%s",
                    current_nonce,
                    address,
                    tx["nonce"],
                )
                number_errors -= 1
            except InvalidNonce:
                if not retry or not number_errors:
                    raise
                logger.error(
                    "address=%s Tx with invalid nonce=%d, retrying recovering nonce again",
                    address,
                    tx["nonce"],
                )
                tx["nonce"] = self.get_nonce_for_account(
                    address, block_identifier=block_identifier
                )
                number_errors -= 1
        # Retries exhausted without a successful send. Raise instead of returning an
        # empty hash that would look like a success to callers.
        raise ValueError(
            f"Could not send transaction for address={address}, retries exhausted"
        )

    def send_eth_to(
        self,
        private_key: str,
        to: str,
        gas_price: int,
        value: Wei,
        gas: int | None = None,
        nonce: int | None = None,
        retry: bool = False,
        block_identifier: BlockIdentifier | None = "pending",
    ) -> bytes:
        """
        Send ether using configured account.

        :param private_key: to
        :param to: to
        :param gas_price: gas_price
        :param value: value(wei)
        :param gas: gas, defaults to 22000
        :param retry: Retry if a problem is found
        :param nonce: Nonce of sender account
        :param block_identifier: Block identifier for nonce calculation
        :return: tx_hash
        """
        assert fast_is_checksum_address(to)

        account = Account.from_key(private_key)

        tx: TxParams = {
            "from": account.address,
            "to": to,
            "value": value,
            "gas": gas or Wei(self.estimate_gas(to, account.address, value)),
            "gasPrice": Wei(gas_price),
            "chainId": self.get_chain_id(),
        }

        if nonce is not None:
            tx["nonce"] = Nonce(nonce)

        return self.send_unsigned_transaction(
            tx, private_key=private_key, retry=retry, block_identifier=block_identifier
        )

    def check_tx_with_confirmations(
        self, tx_hash: EthereumHash, confirmations: int
    ) -> bool:
        """
        Check tx hash and make sure it has the confirmations required.

        :param tx_hash: Hash of the tx
        :param confirmations: Minimum number of confirmations required
        :return: True if tx was mined with the number of confirmations required, False otherwise
        """
        tx_receipt = self.get_transaction_receipt(tx_hash)
        if not tx_receipt or tx_receipt["blockNumber"] is None:
            # If `tx_receipt` exists but `blockNumber` is `None`, tx is still pending (just Parity)
            return False
        else:
            return (
                self.w3.eth.block_number - tx_receipt["blockNumber"]
            ) >= confirmations

    @staticmethod
    def private_key_to_address(private_key):
        return Account.from_key(private_key).address
