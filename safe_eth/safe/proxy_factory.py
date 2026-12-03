import secrets
from abc import ABC, ABCMeta
from collections.abc import Callable
from typing import ClassVar

from eth_abi.packed import encode_packed
from eth_account.signers.local import LocalAccount
from eth_typing import ChecksumAddress
from web3 import Web3
from web3.contract.contract import Contract, ContractFunction

from safe_eth.eth import EthereumClient, EthereumTxSent
from safe_eth.eth.contracts import (
    ContractBase,
    get_paying_proxy_deployed_bytecode,
    get_proxy_1_0_0_deployed_bytecode,
    get_proxy_1_1_1_deployed_bytecode,
    get_proxy_1_1_1_mainnet_deployed_bytecode,
    get_proxy_1_3_0_deployed_bytecode,
    get_proxy_1_4_1_deployed_bytecode,
    get_proxy_1_5_0_deployed_bytecode,
    get_proxy_factory_V1_0_0_contract,
    get_proxy_factory_V1_1_1_contract,
    get_proxy_factory_V1_3_0_contract,
    get_proxy_factory_V1_4_1_contract,
    get_proxy_factory_V1_5_0_contract,
)
from safe_eth.eth.utils import (
    compare_byte_code,
    fast_keccak,
    get_empty_tx_params,
    mk_contract_address_2,
)
from safe_eth.safe.safe_deployments import default_safe_deployments


class ProxyFactory(ContractBase, metaclass=ABCMeta):
    # Mapping of Safe version strings to their corresponding ProxyFactory implementation classes
    _VERSION_MAPPING: ClassVar[dict[str, type["ProxyFactory"]]] = {}
    # Cached on the instance: a cache on the method would keep every instance alive
    _proxy_creation_code: bytes | None = None
    _proxy_runtime_code: bytes | None = None

    def __new__(  # noqa: PYI034
        cls, *args, version: str = "1.5.0", **kwargs
    ) -> "ProxyFactory":
        if cls is not ProxyFactory:
            return super().__new__(cls)

        instance_class = cls._VERSION_MAPPING[version]
        instance = super().__new__(instance_class)
        return instance

    @classmethod
    def from_address(
        cls, factory_address: ChecksumAddress, ethereum_client: EthereumClient
    ) -> "ProxyFactory":
        """
        Create a ProxyFactory instance from a deployed factory address.

        Automatically detects the correct version based on the address.

        :param factory_address: The address of the deployed ProxyFactory contract
        :param ethereum_client: Ethereum client instance
        :return: ProxyFactory instance of the appropriate version (e.g., ProxyFactoryV141, ProxyFactoryV150)
        :raises ValueError: If factory address is not found in safe_deployments
        """
        # Detect version from deployed address
        detected_version = cls.detect_version_from_address(factory_address)

        # Create instance through the version-specific subclass
        version_class = cls._VERSION_MAPPING[detected_version]
        return version_class(factory_address, ethereum_client)

    @staticmethod
    def detect_version_from_address(factory_address: ChecksumAddress) -> str:
        """
        Detect ProxyFactory version from a deployed address.

        :param factory_address: The address of the ProxyFactory contract
        :return: Version string (e.g., "1.5.0")
        :raises ValueError: If factory address is not found in safe_deployments
        """
        for version, deployment_data in default_safe_deployments.items():
            # Check all possible factory key names
            for proxy_factory_contract_name in (
                "SafeProxyFactory",
                "ProxyFactory",
                "GnosisSafeProxyFactory",
            ):
                if factory_address in deployment_data.get(
                    proxy_factory_contract_name, []
                ):
                    return version

        raise ValueError(
            f"Unknown ProxyFactory address: {factory_address}. "
            "Factory address is not registered in safe_deployments."
        )

    @classmethod
    def deploy_contract(
        cls, ethereum_client: EthereumClient, deployer_account: LocalAccount
    ) -> EthereumTxSent:
        """
        Deploy Proxy Factory contract.

        :param ethereum_client:
        :param deployer_account: Ethereum Account
        :return: ``EthereumTxSent`` with the deployed contract address
        """
        contract_fn = cls.get_contract_fn(cls)  # type: ignore[arg-type]
        contract = contract_fn(ethereum_client.w3, None)
        constructor_data = contract.constructor().build_transaction(
            get_empty_tx_params()
        )["data"]
        return ethereum_client.deploy_and_initialize_contract(
            deployer_account, constructor_data
        )

    def get_proxy_creation_code(self) -> bytes:
        """
        Get the creation code of the Proxy.

        :return: Creation code used for the Proxy deployment.
            With this it is easily possible to calculate predicted address.
        """
        if self._proxy_creation_code is None:
            self._proxy_creation_code = (
                self.contract.functions.proxyCreationCode().call()
            )
        return self._proxy_creation_code

    def get_proxy_runtime_code(self) -> bytes:
        """
        Get the runtime code of the Proxy.

        :return: Runtime code of a deployed Proxy. For v1.4.1 onwards the method is not available, so `None`
            will be returned
        """
        if self._proxy_runtime_code is None:
            self._proxy_runtime_code = self.contract.functions.proxyRuntimeCode().call()
        return self._proxy_runtime_code

    def get_deploy_function(
        self, chain_specific: bool, is_l2: bool = False
    ) -> ContractFunction:
        if chain_specific:
            raise NotImplementedError(
                f"createChainSpecificProxyWithNonce is not supported in {self.__class__.__name__}"
            )

        if is_l2:
            raise NotImplementedError(
                f"createProxyWithNonceL2 is not supported in {self.__class__.__name__}"
            )
        return self.contract.functions.createProxyWithNonce

    def check_proxy_code(self, address: ChecksumAddress) -> bool:
        """
        Check if proxy bytecode matches one deployed by the supported Proxy Factories.

        :param address: Ethereum address to check
        :return: ``True`` if proxy is valid, ``False`` otherwise
        """

        def get_proxy_runtime_code() -> bytes | None:
            try:
                return self.get_proxy_runtime_code()
            except NotImplementedError:
                return None

        deployed_proxy_code = self.w3.eth.get_code(address)
        proxy_code_fns = (
            get_proxy_1_5_0_deployed_bytecode,
            get_proxy_1_4_1_deployed_bytecode,
            get_proxy_1_3_0_deployed_bytecode,
            get_proxy_1_1_1_deployed_bytecode,
            get_proxy_1_1_1_mainnet_deployed_bytecode,
            get_proxy_1_0_0_deployed_bytecode,
            get_paying_proxy_deployed_bytecode,
            get_proxy_runtime_code,
        )
        for proxy_code_fn in proxy_code_fns:
            proxy_code = proxy_code_fn()
            if proxy_code and compare_byte_code(deployed_proxy_code, proxy_code):
                return True
        return False

    def _deploy_proxy_contract(
        self,
        deployer_account: LocalAccount,
        deploy_fn: ContractFunction,
        gas: int | None = None,
        gas_price: int | None = None,
        nonce: int | None = None,
    ) -> EthereumTxSent:
        """
        Run the common logic for `createProxy` and `createProxyWithNonce`.

        :param deployer_account:
        :param deploy_fn:
        :param gas:
        :param gas_price:
        :param nonce:
        :return: EthereumTxSent
        """
        tx_params = self.ethereum_client.build_tx_params(
            from_address=deployer_account.address,
            gas=gas,
            gas_price=gas_price,
            nonce=nonce,
        )
        contract_address = deploy_fn.call(tx_params)
        tx = deploy_fn.build_transaction(tx_params)
        tx_hash = self.ethereum_client.send_unsigned_transaction(
            tx, private_key=deployer_account.key
        )

        return EthereumTxSent(tx_hash, tx, contract_address)

    def deploy_proxy_contract(
        self,
        deployer_account: LocalAccount,
        master_copy: ChecksumAddress,
        initializer: bytes = b"",
        gas: int | None = None,
        gas_price: int | None = None,
        nonce: int | None = None,
    ) -> EthereumTxSent:
        """
        Deploy proxy contract via ProxyFactory `createProxy` function (CREATE opcode).

        :param deployer_account: Ethereum account
        :param master_copy: Address the proxy will point at
        :param initializer: Initializer for the deployed proxy
        :param gas: Gas
        :param gas_price: Gas Price
        :param nonce: Nonce
        :return: EthereumTxSent
        """
        create_proxy_fn = self.contract.functions.createProxy(master_copy, initializer)

        return self._deploy_proxy_contract(
            deployer_account, create_proxy_fn, gas=gas, gas_price=gas_price, nonce=nonce
        )

    def calculate_proxy_address(
        self,
        master_copy: ChecksumAddress,
        initializer: bytes,
        salt_nonce: int,
        chain_specific: bool = False,
    ) -> ChecksumAddress:
        """
        Calculate proxy address for calling deploy_proxy_contract_with_nonce.

        :param master_copy:
        :param initializer:
        :param salt_nonce:
        :param chain_specific: Calculate chain specific address (to prevent same address in other chains)
        :return:
        """
        if chain_specific:
            salt_nonce_encoded = fast_keccak(
                encode_packed(
                    ["bytes32", "uint256", "uint256"],
                    [
                        fast_keccak(initializer),
                        salt_nonce,
                        self.ethereum_client.get_chain_id(),
                    ],
                )
            )
        else:
            salt_nonce_encoded = fast_keccak(
                encode_packed(
                    ["bytes32", "uint256"], [fast_keccak(initializer), salt_nonce]
                )
            )

        proxy_creation_code = self.get_proxy_creation_code()
        deployment_data = encode_packed(
            ["bytes", "uint256"], [proxy_creation_code, int(master_copy, 0)]
        )

        return mk_contract_address_2(self.address, salt_nonce_encoded, deployment_data)

    def deploy_proxy_contract_with_nonce(
        self,
        deployer_account: LocalAccount,
        master_copy: ChecksumAddress,
        initializer: bytes = b"",
        salt_nonce: int | None = None,
        gas: int | None = None,
        gas_price: int | None = None,
        nonce: int | None = None,
        chain_specific: bool = False,
        is_l2: bool = False,
    ) -> EthereumTxSent:
        """
        Deploy proxy contract via Proxy Factory `createProxyWithNonce` (CREATE2 opcode).

        :param deployer_account: Ethereum account
        :param master_copy: Address the proxy will point at
        :param initializer: Initializer for the deployed proxy
        :param salt_nonce: Uint256 for ``CREATE2`` salt. If not provided, a random one will be used
        :param gas: Gas
        :param gas_price: Gas Price
        :param nonce: Nonce
        :param chain_specific: Calculate chain specific address (to prevent same address in other chains)
        :param is_l2: L2 deployment function
        :return: EthereumTxSent
        """
        function = self.get_deploy_function(chain_specific, is_l2)
        salt_nonce = salt_nonce if salt_nonce is not None else secrets.randbits(256)
        create_proxy_fn = function(master_copy, initializer, salt_nonce)

        return self._deploy_proxy_contract(
            deployer_account, create_proxy_fn, gas=gas, gas_price=gas_price, nonce=nonce
        )


class ProxyFactoryV100(ProxyFactory):
    def get_contract_fn(self) -> Callable[[Web3, ChecksumAddress | None], Contract]:
        return get_proxy_factory_V1_0_0_contract


class ProxyFactoryV111(ProxyFactory):
    def get_contract_fn(self) -> Callable[[Web3, ChecksumAddress | None], Contract]:
        return get_proxy_factory_V1_1_1_contract


class ProxyFactoryV130(ProxyFactory):
    def get_contract_fn(self) -> Callable[[Web3, ChecksumAddress | None], Contract]:
        return get_proxy_factory_V1_3_0_contract


class ProxyFactoryCompatibilityAdapter(ProxyFactory, ABC):
    """
    Adapter for Safe Proxy Factory contracts v1.4.1 and later.

    Overrides some methods to handle API changes in newer contract versions.
    """

    def get_proxy_runtime_code(self) -> bytes:
        """
        Get the runtime code of the Proxy, not available from v1.4.1 onwards.

        :return: From v1.4.1 onwards the method is not available
        :raises: NotImplementedError
        """
        raise NotImplementedError(
            "Deprecated, only creation code is available using `get_proxy_creation_code`"
        )

    def deploy_proxy_contract(self, *args, **kwargs):
        """
        Deploy a proxy with ``createProxy``, not available from v1.4.1 onwards.

        .. deprecated:: ``createProxy`` function was deprecated in v1.4.1, use ``deploy_proxy_contract_with_nonce``

        :param args:
        :param kwargs:
        :return:
        """
        raise NotImplementedError("Deprecated, use `deploy_proxy_contract_with_nonce`")


class ProxyFactoryV141(ProxyFactoryCompatibilityAdapter):
    def get_deploy_function(
        self, chain_specific: bool, is_l2: bool = False
    ) -> ContractFunction:
        if is_l2:
            raise NotImplementedError(
                "createProxyWithNonceL2 or createChainSpecificProxyWithNonceL2 is not supported in ProxyFactoryV141"
            )
        return (
            self.contract.functions.createChainSpecificProxyWithNonce
            if chain_specific
            else super().get_deploy_function(chain_specific)
        )

    def get_contract_fn(self) -> Callable[[Web3, ChecksumAddress | None], Contract]:
        return get_proxy_factory_V1_4_1_contract


class ProxyFactoryV150(ProxyFactoryCompatibilityAdapter):
    def get_contract_fn(self) -> Callable[[Web3, ChecksumAddress | None], Contract]:
        return get_proxy_factory_V1_5_0_contract

    def get_deploy_function(
        self, chain_specific: bool, is_l2: bool = False
    ) -> ContractFunction:
        if chain_specific and is_l2:
            return self.contract.functions.createChainSpecificProxyWithNonceL2
        elif not chain_specific and is_l2:
            return self.contract.functions.createProxyWithNonceL2
        elif chain_specific and not is_l2:
            return self.contract.functions.createChainSpecificProxyWithNonce
        else:
            return self.contract.functions.createProxyWithNonce


# Populate version mapping after all subclasses are defined
ProxyFactory._VERSION_MAPPING = {
    "1.0.0": ProxyFactoryV100,
    "1.1.1": ProxyFactoryV111,
    "1.3.0": ProxyFactoryV130,
    "1.4.1": ProxyFactoryV141,
    "1.5.0": ProxyFactoryV150,
}
