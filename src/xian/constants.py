from pathlib import Path


class Constants:
    COMETBFT_HOME = Path.home() / Path(".cometbft/")
    COMETBFT_CONFIG = COMETBFT_HOME / Path("config/config.toml")
    XIAN_CONFIG = COMETBFT_HOME / Path("config/xian.toml")
    COMETBFT_GENESIS = COMETBFT_HOME / Path("config/genesis.json")
    STORAGE_HOME = COMETBFT_HOME / Path("xian/")

    def __init__(self, home: Path | None = None):
        if home is not None:
            self.COMETBFT_HOME = home
            self.COMETBFT_CONFIG = home / "config/config.toml"
            self.XIAN_CONFIG = home / "config/xian.toml"
            self.COMETBFT_GENESIS = home / "config/genesis.json"
            self.STORAGE_HOME = home / "xian"

    NONCE_FILENAME = "__n"
    PENDING_NONCE_FILENAME = "__pn"

    LATEST_BLOCK_KEY = "__latest_block"
    MATRICT_POOL_ID_KEY = "__matrict_pool_id"
    LATEST_BLOCK_HASH_KEY = "__latest_block.hash"
    LATEST_BLOCK_HEIGHT_KEY = "__latest_block.height"
    DUST_EXPONENT = 8

    OkCode = 0
    ErrorCode = 1
