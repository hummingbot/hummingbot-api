"""
Guard against the dead "msgpack-python" 0.5.6 package shadowing msgpack>=1.0.

Both distributions install into the same msgpack/ package. msgpack-python 0.5.6 encodes
strings of 32+ bytes as raw16 (0xda) instead of str8 (0xd9). Hyperliquid signs the msgpack of
each action, and every order carries a 34-character cloid, so with the old encoder every order
is rejected with "User or API Wallet 0x... does not exist" (a different address each time).

Run with: pytest test/test_msgpack_encoding.py -v
"""
import msgpack


def test_msgpack_is_a_modern_release():
    assert msgpack.version >= (1, 0, 0), f"msgpack {msgpack.version} is installed; msgpack-python 0.5.6 likely shadowed it"


def test_long_strings_encode_as_str8_like_the_hyperliquid_sdk():
    cloid = "0x" + "0" * 32
    assert msgpack.packb(cloid)[0] == 0xD9
