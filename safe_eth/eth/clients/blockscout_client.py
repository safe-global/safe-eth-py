import json
import os
from typing import Any
from urllib.parse import urljoin

import aiohttp
import requests
from eth_typing import ChecksumAddress

from ...util.http import wrap_http_exceptions
from .. import EthereumNetwork
from .contract_metadata import ContractMetadata


class BlockscoutClientException(Exception):
    pass


class BlockScoutConfigurationProblem(BlockscoutClientException):
    pass


class BlockscoutApiKeyError(BlockscoutClientException):
    """
    The PRO API rejected the request because of the API key.

    The API key is wrong (HTTP 401), or it is missing or out of credits (HTTP 402).
    """


class BlockscoutRateLimitError(BlockscoutClientException):
    pass


class BlockscoutConnectionError(BlockscoutClientException, ConnectionError):
    """Blockscout could not be reached, or its response could not be decoded."""


class BlockscoutHttpError(BlockscoutClientException):
    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__(f"Error connecting to Blockscout, HTTP {status_code}")


class BlockscoutClient:
    # Networks with no public Blockscout instance use this url, which needs an API key
    PRO_API_URL = "https://api.blockscout.com/"
    # ``message`` of the HTTP 404 that Blockscout returns when there is no verified
    # contract for the address. Any other 404 (dead instance, network not served by the
    # PRO API) is an error
    NOT_FOUND_MESSAGE = "Not found"
    NETWORK_WITH_URL = {
        EthereumNetwork.ACALA_NETWORK: "https://blockscout.acala.network/api/v2/",
        EthereumNetwork.ALEPH_ZERO_EVM: "https://evm-explorer.alephzero.org/api/v2/",
        EthereumNetwork.ARBITRUM_BLUEBERRY: "https://arb-blueberry.gelatoscout.com/api/v2/",
        EthereumNetwork.ARTHERA_MAINNET: "https://explorer.arthera.net/api/v2/",
        EthereumNetwork.ARTHERA_TESTNET: "https://explorer-test.arthera.net/api/v2/",
        EthereumNetwork.ASTAR_ZKEVM: "https://astar-zkevm.explorer.startale.com/api/v2/",
        EthereumNetwork.AURORIA_TESTNET: "https://auroria.explorer.stratisevm.com/api/v2/",
        EthereumNetwork.BAHAMUT: "https://api.ftnscan.com/api/v2/",
        EthereumNetwork.BOB_SEPOLIA: "https://bob-sepolia.explorer.gobob.xyz/api/v2/",
        EthereumNetwork.BITROCK_TESTNET: "https://testnetscan.bit-rock.io/api/v2/",
        EthereumNetwork.CONNEXT_SEPOLIA: "https://scan.testnet.everclear.org/api/v2/",
        EthereumNetwork.CELO_MAINNET: "https://celo.blockscout.com/api/v2/",
        EthereumNetwork.CREDITCOIN: "https://creditcoin.blockscout.com/api/v2/",
        EthereumNetwork.DODOCHAIN_TESTNET: "https://testnet-scan.dodochain.com/api/v2/",
        EthereumNetwork.EVERCLEAR_MAINNET: "https://scan.everclear.org/api/v2/",
        EthereumNetwork.EVMOS: "https://evm.evmos.org/api/v2/",
        EthereumNetwork.ETHERLINK_MAINNET: "https://explorer.etherlink.com/api/v2/",
        EthereumNetwork.EXSAT_MAINNET: "https://scan.exsat.network/api/v2/",
        EthereumNetwork.EXSAT_TESTNET: "https://scan-testnet.exsat.network/api/v2/",
        EthereumNetwork.FLARE_MAINNET: "https://flare-explorer.flare.network/api/v2/",
        EthereumNetwork.FLARE_TESTNET_COSTON2: "https://coston2-explorer.flare.network/api/v2/",
        EthereumNetwork.GAME7: "https://mainnet.game7.io/api/v2/",
        EthereumNetwork.GAME7_TESTNET: "https://testnet.game7.io/api/v2/",
        EthereumNetwork.GNOSIS: "https://api.blockscout.com/100/api/v2/",
        EthereumNetwork.GNOSIS_CHIADO_TESTNET: "https://api.blockscout.com/10200/api/v2/",
        EthereumNetwork.GPT_MAINNET: "https://explorer.gptprotocol.io/api/v2/",
        EthereumNetwork.HAQQ_CHAIN_TESTNET: "https://explorer.testedge2.haqq.network/api/v2/",
        EthereumNetwork.HAQQ_NETWORK: "https://explorer.haqq.network/api/v2/",
        EthereumNetwork.HASHKEY_CHAIN: "https://explorer.hsk.xyz/api/v2/",
        EthereumNetwork.HASHKEY_CHAIN_TESTNET: "https://hashkeychain-testnet-explorer.alt.technology/api/v2/",
        EthereumNetwork.IOTA_EVM: "https://explorer.evm.iota.org/api/v2/",
        EthereumNetwork.INK: "https://explorer.inkonchain.com/api/v2/",
        EthereumNetwork.INK_SEPOLIA: "https://explorer-sepolia.inkonchain.com/api/v2/",
        EthereumNetwork.JAPAN_OPEN_CHAIN_MAINNET: "https://mainnet.japanopenchain.org/api/v2/",
        EthereumNetwork.JAPAN_OPEN_CHAIN_TESTNET: "https://explorer.testnet.japanopenchain.org/api/v2/",
        EthereumNetwork.KAIA_KAIROS_TESTNET: "https://baobab.scope.klaytn.com/api/v2/",
        EthereumNetwork.KAIA_MAINNET: "https://scope.klaytn.com/api/v2/",
        EthereumNetwork.KROMA: "https://blockscout.kroma.network/api/v2/",
        EthereumNetwork.KROMA_SEPOLIA: "https://blockscout.sepolia.kroma.network/api/v2/",
        EthereumNetwork.LINEA: "https://api-explorer.linea.build/api/v2/",
        EthereumNetwork.LISK: "https://blockscout.lisk.com/api/v2/",
        EthereumNetwork.LISK_SEPOLIA_TESTNET: "https://sepolia-blockscout.lisk.com/api/v2/",
        EthereumNetwork.LORENZO: "https://scan.lorenzo-protocol.xyz/api/v2/",
        EthereumNetwork.MANTLE: "https://explorer.mantle.xyz/api/v2/",
        EthereumNetwork.MANTLE_SEPOLIA_TESTNET: "https://explorer.sepolia.mantle.xyz/api/v2/",
        EthereumNetwork.MANTLE_TESTNET: "https://explorer.testnet.mantle.xyz/api/v2/",
        EthereumNetwork.MANTLE_TESTNET: "https://explorer.testnet.mantle.xyz/api/v2/",
        EthereumNetwork.MANTA_PACIFIC_MAINNET: "https://pacific-explorer.manta.network/api/v2/",
        EthereumNetwork.MEGAETH_MAINNET: "https://megaeth.blockscout.com/api/v2/",
        EthereumNetwork.METER_MAINNET: "https://scan.meter.io/api/v2/",
        EthereumNetwork.METER_TESTNET: "https://scan-warringstakes.meter.io/api/v2/",
        EthereumNetwork.MODE: "https://explorer.mode.network/api/v2/",
        EthereumNetwork.MODE_TESTNET: "https://sepolia.explorer.mode.network/api/v2/",
        EthereumNetwork.NAL_SEPOLIA_TESTNET: "https://testnet-scan.nal.network/api/v2/",
        EthereumNetwork.NEON_EVM_DEVNET: "https://neon-devnet.blockscout.com/api/v2/",
        EthereumNetwork.NEON_EVM_MAINNET: "https://neon.blockscout.com/api/v2/",
        EthereumNetwork.OP_CELESTIA_RASPBERRY: "https://opcelestia-raspberry.gelatoscout.com/api/v2/",
        EthereumNetwork.OP_SEPOLIA_TESTNET: "https://optimism-sepolia.blockscout.com/api/v2/",
        EthereumNetwork.PLUME_DEVNET: "https://test-explorer.plumenetwork.xyz/api/v2/",
        EthereumNetwork.PLUME_MAINNET: "https://phoenix-explorer.plumenetwork.xyz/api/v2/",
        EthereumNetwork.Q_MAINNET: "https://explorer.q.org/api/v2/",
        EthereumNetwork.Q_TESTNET: "https://explorer.qtestnet.org/api/v2/",
        EthereumNetwork.REDSTONE: "https://explorer.redstone.xyz/api/v2/",
        EthereumNetwork.RE_AL: "https://explorer.re.al/api/v2/",
        EthereumNetwork.REYA_NETWORK: "https://explorer.reya.network/api/v2/",
        EthereumNetwork.ROOTSTOCK_MAINNET: "https://rootstock.blockscout.com/api/v2/",
        EthereumNetwork.ROOTSTOCK_TESTNET: "https://rootstock-testnet.blockscout.com/api/v2/",
        EthereumNetwork.SAAKURU_MAINNET: "https://explorer.saakuru.network/api/v2/",
        EthereumNetwork.SNAXCHAIN: "https://explorer.snaxchain.io/api/v2/",
        EthereumNetwork.SONGBIRD_CANARY_NETWORK: "https://songbird-explorer.flare.network/api/v2/",
        EthereumNetwork.SONGBIRD_TESTNET_COSTON: "https://coston-explorer.flare.network/api/v2/",
        EthereumNetwork.STORY_ODYSSEY_TESTNET: "https://odyssey-testnet-explorer.storyscan.xyz/api/v2/",
        EthereumNetwork.SWELLCHAIN: "https://explorer.swellnetwork.io/api/v2/",
        EthereumNetwork.SWELLCHAIN_TESTNET: "https://swell-testnet-explorer.alt.technology/api/v2/",
        EthereumNetwork.TAIKO_HEKLA_L2: "https://blockscoutapi.hekla.taiko.xyz/api/v2/",
        EthereumNetwork.VANA_MOKSHA_TESTNET: "https://api.moksha.vanascan.io/api/v2/",
        EthereumNetwork.ZETACHAIN_TESTNET: "https://zetachain-athens-3.blockscout.com/api/v2/",
        EthereumNetwork.ZORA: "https://explorer.zora.energy/api/v2/",
        EthereumNetwork.ZORA_SEPOLIA_TESTNET: "https://sepolia.explorer.zora.energy/api/v2/",
        EthereumNetwork.EVM_ON_FLOW: "https://evm.flowscan.io/api/v2/",
        EthereumNetwork.FLOW_EVM_TESTNET: "https://evm-testnet.flowscan.io/api/v2/",
        EthereumNetwork.BIRDLAYER: "https://scan.birdlayer.xyz/api/v2/",
        EthereumNetwork.TAC_TURIN: "https://turin.explorer.tac.build/api/v2/",
        EthereumNetwork.ALEPH_ZERO: "https://evm-explorer-testnet.alephzero.org/api/v2/",
        EthereumNetwork.AUTONOMYS_TAURUS_TESTNET: "https://explorer.auto-evm.taurus.autonomys.xyz/api/v2/",
        EthereumNetwork.STORY: "https://mainnet.storyscan.xyz/api/v2/",
        EthereumNetwork.AUTONITY_PICCADILLY_TIBER_TESTNET: "https://piccadilly.autonity.org/api/v2/",
        EthereumNetwork.SONEIUM_TESTNET_MINATO: "https://soneium-minato.blockscout.com/api/v2/",
        EthereumNetwork.IMMUTABLE_ZKEVM: "https://api.blockscout.com/13371/api/v2/",
        EthereumNetwork.IMMUTABLE_ZKEVM_TESTNET: "https://api.blockscout.com/13473/api/v2/",
        EthereumNetwork.ARENA_Z: "https://explorer.arena-z.gg/api/v2/",
        EthereumNetwork.TAC_SAINT_PETERSBURG: "https://spb.explorer.tac.build/api/v2/",
        EthereumNetwork.TAC_MAINNET: "https://explorer.tac.build/api/v2/",
        EthereumNetwork.SHAPE: "https://shapescan.xyz/api/v2/",
        EthereumNetwork.SHAPE_SEPOLIA_TESTNET: "https://sepolia.shapescan.xyz/api/v2/",
        EthereumNetwork.STORY_AENEID_TESTNET: "https://aeneid.datanetscan.io/api/v2/",
        EthereumNetwork.ETHEREAL_TESTNET: "https://explorer-ethereal-testnet.t.conduit.xyz/api/v2/",
        EthereumNetwork.ENI_MAINNET: "https://scan.eniac.network/api/v2/",
        EthereumNetwork.VANA: "https://vanascan.io/api/v2/",
        EthereumNetwork.PAIX_DEVELOPMENT_NETWORK: "https://blockscout.ppaix.com/api/v2/",
        EthereumNetwork.INCENTIV_TESTNET: "https://explorer-testnet.incentiv.io/api/v2/",
        EthereumNetwork.AUTONOMYS_CHRONOS_TESTNET: "https://explorer.auto-evm.chronos.autonomys.xyz/api/v2/",
        EthereumNetwork.BOB: "https://explorer-bob-mainnet-0.t.conduit.xyz/api/v2/",
        EthereumNetwork.CITREA_TESTNET: "https://explorer.testnet.citrea.xyz/api/v2/",
        EthereumNetwork.VANA_MOKSHA_TESTNET: "https://moksha.vanascan.io/api/v2/",
        EthereumNetwork.MINT_MAINNET: "https://explorer-mint-mainnet-0.t.conduit.xyz/api/v2/",
        EthereumNetwork.MANTRACHAIN_TESTNET: "https://explorer.dukong.io/api/v2/",
        EthereumNetwork.SAGAEVM: "https://api-sagaevm.sagaexplorer.io/api/v2/",
        EthereumNetwork.GRAVITY_ALPHA_MAINNET: "https://explorer-gravity-mainnet-0.t.conduit.xyz/api/v2/",
        EthereumNetwork.GRAVITY_ALPHA_TESTNET_SEPOLIA: "https://explorer-gravity-alpha-testnet-sepolia-3ggx92odhy.t.conduit.xyz/api/v2/",
        EthereumNetwork.ASTAR: "https://astar.blockscout.com/api/v2/",
        EthereumNetwork.AUTONOMYS_MAINNET: "https://explorer.auto-evm.mainnet.autonomys.xyz/api/v2/",
        EthereumNetwork.ETHERLINK_TESTNET: "https://testnet.explorer.etherlink.com/api/v2/",
        EthereumNetwork.EDU_CHAIN_TESTNET: "https://edu-chain-testnet.blockscout.com/api/v2/",
        EthereumNetwork.LINEA_SEPOLIA: "https://api-explorer.sepolia.linea.build/api/v2/",
        EthereumNetwork.ZETACHAIN_MAINNET: "https://zetascan.com/api/v2/",
        EthereumNetwork.ETHEREAL_TESTNET: "https://explorer-ethereal-testnet-0.t.conduit.xyz/api/v2/",
        EthereumNetwork.ZETACHAIN_TESTNET: "https://testnet.zetascan.com/api/v2/",
        EthereumNetwork.ETHERLINK_SHADOWNET_TESTNET: "https://shadownet.explorer.etherlink.com/api/v2/",
        EthereumNetwork.HPP_MAINNET: "https://explorer.hpp.io/api/v2/",
        EthereumNetwork.HPP_SEPOLIA: "https://sepolia-explorer.hpp.io/api/v2/",
        EthereumNetwork.MORPH_HOODI: "https://explorer-api-hoodi.morphl2.io/api/v2/",
        EthereumNetwork.DOGEOS_CHIKYŪ_TESTNET: "https://blockscout.testnet.dogeos.com/api/v2/",
        EthereumNetwork.ALPEN_TESTNET_II: "https://explorer.testnet.alpenlabs.io/api/v2/",
        EthereumNetwork.TAIKO_HOODI: "https://blockscoutapi.hoodi.taiko.xyz/api/v2/",
        EthereumNetwork.ADI_CHAIN: "https://explorer-bls.adifoundation.ai/api/v2/",
        EthereumNetwork.LITVM_LITEFORGE_TESTNET: "https://liteforge.explorer.caldera.xyz/api/v2/",
        EthereumNetwork.MIZUHIKI_TESTNET_AWAJI: "https://awaji.blockscout.com/api/v2/",
        EthereumNetwork.MOCA_CHAIN_TESTNET: "https://testnet-scan.mocachain.org/api/v2/",
        EthereumNetwork.GRAVITY: "https://api.mainnet-explorer.gravity.xyz/api/v2/",
        EthereumNetwork.FLUENT_TESTNET: "https://testnet.fluentscan.xyz/api/v2/",
        EthereumNetwork.WHITECHAIN: "https://explorer.whitechain.io/api/v2/",
        EthereumNetwork.MORPH: "https://explorer-api.morph.network/api/v2/",
        EthereumNetwork.HEMI: "https://explorer.hemi.xyz/api/v2/",
        EthereumNetwork.FLUENT: "https://fluentscan.xyz/api/v2/",
        EthereumNetwork.ROBINHOOD_CHAIN_TESTNET: "https://explorer.testnet.chain.robinhood.com/api/v2/",
        EthereumNetwork.SCROLL: "https://scrollscan.com/api/v2/",
        EthereumNetwork.BOT_CHAIN_MAINNET: "https://scan.botchain.ai/api/v2/",
        EthereumNetwork.WHITECHAIN_SEPOLIA: "https://explorer.testnet.whitechain.io/api/v2/",
        EthereumNetwork.ARC_TESTNET: "https://explorer.testnet.arc.io/api/v2/",
        EthereumNetwork.AURORA_MAINNET: "https://explorer.aurora.dev/api/v2/",
    }

    def __init__(
        self,
        network: EthereumNetwork,
        request_timeout: int = int(
            os.environ.get("BLOCKSCOUT_CLIENT_REQUEST_TIMEOUT", "10")
        ),
        api_key: str | None = None,
    ):
        """
        Build a client for the Blockscout instance of ``network``.

        :param network:
        :param request_timeout: Request timeout (seconds)
        :param api_key: Blockscout PRO API key, required for the networks served by
            ``PRO_API_URL``. It is only sent to the PRO API, in the ``Authorization``
            header so it is not part of the url
        :raises BlockScoutConfigurationProblem: If the network is not supported, or it
            is served by the PRO API and no ``api_key`` is provided
        """
        self.network = network
        self.request_timeout = request_timeout
        self.api_url = self.NETWORK_WITH_URL.get(network, "")
        if not self.api_url:
            raise BlockScoutConfigurationProblem(
                f"Network {network.name} - {network.value} not supported"
            )
        self.http_headers: dict[str, str] = {}
        if self.api_url.startswith(self.PRO_API_URL):
            if not api_key:
                raise BlockScoutConfigurationProblem(
                    f"Network {network.name} - {network.value} needs a Blockscout "
                    "PRO API key"
                )
            self.http_headers["Authorization"] = f"Bearer {api_key}"
        self.http_session = requests.Session()
        self.http_session.headers.update(self.http_headers)

    def build_url(self, path: str) -> str:
        return urljoin(self.api_url, path)

    @staticmethod
    def _build_http_error(status_code: int) -> BlockscoutClientException:
        if status_code in (401, 402):
            return BlockscoutApiKeyError(
                "Blockscout rejected the API key (wrong, missing or out of credits), "
                f"HTTP {status_code}"
            )
        if status_code == 429:
            return BlockscoutRateLimitError(f"Rate limit reached, HTTP {status_code}")
        return BlockscoutHttpError(status_code)

    @classmethod
    def _process_response(
        cls, status_code: int, response_text: str
    ) -> dict[str, Any] | None:
        """
        Decode a Blockscout response, or raise the exception for its HTTP status.

        :param status_code: HTTP status code of the response
        :param response_text: Body of the response
        :return: Decoded response, ``None`` if there is no verified contract for the
            address
        :raises BlockscoutApiKeyError: If the PRO API key is wrong, missing or out of
            credits
        :raises BlockscoutRateLimitError: If the rate limit is reached
        :raises BlockscoutHttpError: For any other non ok HTTP status code
        :raises json.JSONDecodeError: If a successful response is not JSON
        """
        if status_code == 404:
            try:
                response_json = json.loads(response_text)
            except json.JSONDecodeError:
                response_json = None
            if (
                isinstance(response_json, dict)
                and response_json.get("message") == cls.NOT_FOUND_MESSAGE
            ):
                return None
        if status_code >= 400:
            raise cls._build_http_error(status_code)
        return json.loads(response_text)

    def _do_request(self, url: str) -> dict[str, Any] | None:
        """
        Request ``url`` and return the decoded response.

        :raises BlockscoutConnectionError: If Blockscout cannot be reached or the
            response cannot be decoded
        """
        with wrap_http_exceptions(url, BlockscoutConnectionError):
            response = self.http_session.get(url, timeout=self.request_timeout)
            return self._process_response(response.status_code, response.text)

    @staticmethod
    def _get_implementation_address(
        implementations: list[dict[str, Any]],
    ) -> str | None:
        """
        Return the implementation address of a proxy, `None` if there is none.

        Blockscout v8.1 and newer return it as `address_hash`, v8.0 and older as
        `address`. v8.1 returns both, so `address_hash` is read first.

        :param implementations:
        :return:
        """
        if not implementations:
            return None
        implementation = implementations[0]
        return implementation.get("address_hash") or implementation.get("address")

    @classmethod
    def _process_contract_metadata(
        cls,
        contract_data: dict[str, Any],
    ) -> ContractMetadata | None:
        """
        Return a ContractMetadata from BlockScout response.

        :param contract_data:
        :return:
        """
        if abi := contract_data.get("abi"):
            name = contract_data["name"]
            implementations: list = contract_data.get("implementations", [])
            return ContractMetadata(
                name,
                abi,
                False,
                cls._get_implementation_address(implementations),
            )
        return None

    def get_contract_metadata(
        self, address: ChecksumAddress
    ) -> ContractMetadata | None:
        contract_request = self.build_url(f"smart-contracts/{address}")
        contract_data = self._do_request(contract_request)
        if contract_data:
            return self._process_contract_metadata(contract_data)
        return None


class AsyncBlockscoutClient(BlockscoutClient):
    def __init__(
        self,
        network: EthereumNetwork,
        request_timeout: int = int(
            os.environ.get("BLOCKSCOUT_CLIENT_REQUEST_TIMEOUT", "10")
        ),
        max_requests: int = int(
            os.environ.get("BLOCKSCOUT_CLIENT_MAX_REQUESTS", "100")
        ),
        api_key: str | None = None,
    ):
        super().__init__(network, request_timeout, api_key=api_key)
        # Limit simultaneous connections to the same host.
        self.async_session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit_per_host=max_requests),
            headers=self.http_headers,
        )

    async def _async_do_request(self, url: str) -> dict[str, Any] | None:
        """Asynchronous version of _do_request."""
        with wrap_http_exceptions(url, BlockscoutConnectionError):
            async with self.async_session.get(
                url, timeout=aiohttp.ClientTimeout(total=self.request_timeout)
            ) as response:
                return self._process_response(
                    response.status, await response.text(errors="replace")
                )

    async def async_get_contract_metadata(
        self, address: ChecksumAddress
    ) -> ContractMetadata | None:
        contract_request = self.build_url(f"smart-contracts/{address}")
        contract_data = await self._async_do_request(contract_request)
        if contract_data:
            return self._process_contract_metadata(contract_data)
        return None
