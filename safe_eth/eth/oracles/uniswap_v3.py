import functools
import logging
from functools import cached_property
from typing import ClassVar

from eth_abi.exceptions import DecodingError
from eth_typing import ChecksumAddress, HexAddress, HexStr
from web3.contract import Contract
from web3.exceptions import Web3Exception

from .. import EthereumClient, EthereumNetwork
from ..constants import NULL_ADDRESS
from ..contracts import get_erc20_contract
from .abis.uniswap_v3 import (
    uniswap_v3_factory_abi,
    uniswap_v3_pool_abi,
    uniswap_v3_router_abi,
)
from .exceptions import CannotGetPriceFromOracle
from .oracles import PriceOracle
from .utils import get_decimals

logger = logging.getLogger(__name__)


class UniswapV3Oracle(PriceOracle):
    # https://docs.uniswap.org/protocol/reference/deployments
    DEFAULT_ROUTER_ADDRESS = "0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45"
    ROUTER_ADDRESSES: ClassVar[dict[EthereumNetwork, str]] = {
        # SwapRouter02
        EthereumNetwork.MAINNET: DEFAULT_ROUTER_ADDRESS,
        EthereumNetwork.CELO_MAINNET: "0x5615CDAb10dc425a742d643d949a7F474C01abc4",
    }

    # Cache to optimize calculation: https://docs.uniswap.org/sdk/guides/fetching-prices#understanding-sqrtprice
    PRICE_CONVERSION_CONSTANT = 2**192

    def __init__(
        self,
        ethereum_client: EthereumClient,
        uniswap_v3_router_address: ChecksumAddress | None = None,
    ):
        """
        Build the oracle.

        :param ethereum_client:
        :param uniswap_v3_router_address: Provide a custom `SwapRouter02` address
        """
        self.ethereum_client = ethereum_client
        self.w3 = ethereum_client.w3

        self.router_address = uniswap_v3_router_address or self.ROUTER_ADDRESSES.get(
            self.ethereum_client.get_network(), self.DEFAULT_ROUTER_ADDRESS
        )
        self.factory = self.get_factory()

    @classmethod
    def is_available(
        cls,
        ethereum_client: EthereumClient,
        uniswap_v3_router_address: ChecksumAddress | None = None,
    ) -> bool:
        """
        Check if Uniswap V3 is available.

        :param ethereum_client:
        :param uniswap_v3_router_address: Provide a custom `SwapRouter02` address
        :return: `True` if Uniswap V3 is available for the EthereumClient provided, `False` otherwise
        """
        router_address = ChecksumAddress(
            HexAddress(
                HexStr(
                    uniswap_v3_router_address
                    or cls.ROUTER_ADDRESSES.get(
                        ethereum_client.get_network(), cls.DEFAULT_ROUTER_ADDRESS
                    )
                )
            )
        )
        return ethereum_client.is_contract(router_address)

    def get_factory(self) -> Contract:
        """
        Return the factory contract, which creates the pools for token pairs.

        :return: Uniswap V3 Factory Contract
        """
        try:
            factory_address = self.router.functions.factory().call()
        except Web3Exception as exc:
            raise ValueError(
                f"Uniswap V3 Router Contract {self.router_address} does not exist"
            ) from exc
        return self.w3.eth.contract(factory_address, abi=uniswap_v3_factory_abi)

    @cached_property
    def router(self) -> Contract:
        """
        Router knows the `Uniswap Factory` and `Wrapped Eth` addresses for the network.

        :return: Uniswap V3 Router Contract
        """
        router_address = ChecksumAddress(HexAddress(HexStr(self.router_address)))
        return self.w3.eth.contract(address=router_address, abi=uniswap_v3_router_abi)

    @cached_property
    def weth_address(self) -> ChecksumAddress:
        """Wrapped ether checksummed address."""
        return self.router.functions.WETH9().call()

    @functools.lru_cache(maxsize=512)  # noqa: B019 - long-lived oracle, bounded cache
    def get_pool_address(
        self, token_address: str, token_address_2: str, fee: int | None = 3000
    ) -> ChecksumAddress | None:
        """
        Get pool address for tokens with a given fee (by default, 0.3).

        :param token_address:
        :param token_address_2:
        :param fee: Uniswap V3 uses 0.3 as the default fee
        :return: Pool address
        """
        pool_address = self.factory.functions.getPool(
            token_address, token_address_2, fee
        ).call()
        if pool_address == NULL_ADDRESS:
            return None

        return pool_address

    def get_price(
        self, token_address: str, token_address_2: str | None = None
    ) -> float:
        """
        Get the price of a token.

        :param token_address:
        :param token_address_2:
        :return: price for `token_address` related to `token_address_2`. If `token_address_2` is not
            provided, `Wrapped Eth` address will be used
        """
        token_address_2 = token_address_2 or self.weth_address
        if token_address == token_address_2:
            return 1.0

        reversed = token_address.lower() > token_address_2.lower()

        # Make it cache friendly as order does not matter
        args = (
            (token_address_2, token_address)
            if reversed
            else (token_address, token_address_2)
        )
        pool_address = self.get_pool_address(*args)

        if not pool_address:
            raise CannotGetPriceFromOracle(
                f"Uniswap V3 pool does not exist for {token_address} and {token_address_2}"
            )

        # Decimals needs to be adjusted
        token_decimals = get_decimals(token_address, self.ethereum_client)
        token_2_decimals = get_decimals(token_address_2, self.ethereum_client)

        token_address_checksum = ChecksumAddress(HexAddress(HexStr(token_address)))
        token_address2_checksum = (
            ChecksumAddress(HexAddress(HexStr(token_address_2)))
            if token_address_2
            else None
        )

        pool_contract = self.w3.eth.contract(pool_address, abi=uniswap_v3_pool_abi)
        try:
            (
                token_balance,
                token_2_balance,
                pool_contract_balance,
            ) = self.ethereum_client.batch_call(
                [
                    get_erc20_contract(
                        self.ethereum_client.w3, token_address_checksum
                    ).functions.balanceOf(pool_address),
                    get_erc20_contract(
                        self.ethereum_client.w3, token_address2_checksum
                    ).functions.balanceOf(pool_address),
                    pool_contract.functions.slot0(),
                ]
            )
            if pool_contract_balance is not None:
                sqrt_price_x96, _, _, _, _, _, _ = pool_contract_balance
            else:
                sqrt_price_x96 = 0

            if (token_balance / 10**token_decimals) < 2 or (
                token_2_balance / 10**token_2_decimals
            ) < 2:
                message = (
                    f"Not enough liquidity on uniswap v3 for pair token_1={token_address} "
                    f"token_2={token_address_2}, at least 2 units of each token are required"
                )
                logger.debug(message)
                raise CannotGetPriceFromOracle(message)
        except (
            Web3Exception,
            DecodingError,
            ValueError,
        ) as e:
            message = (
                f"Cannot get uniswap v3 price for pair token_1={token_address} "
                f"token_2={token_address_2}"
            )
            logger.debug(message)
            raise CannotGetPriceFromOracle(message) from e

        # https://docs.uniswap.org/sdk/guides/fetching-prices
        if not reversed:
            # Multiplying by itself is way faster than exponential
            price = (sqrt_price_x96 * sqrt_price_x96) / self.PRICE_CONVERSION_CONSTANT
        else:
            price = self.PRICE_CONVERSION_CONSTANT / (sqrt_price_x96 * sqrt_price_x96)

        return price * 10 ** (token_decimals - token_2_decimals)
