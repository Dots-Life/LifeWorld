"""Check that the native product gateway participates in the time cut."""

import argparse
from pathlib import Path


def check(source: Path):
    text = source.read_text()
    header = (source.parents[3] / "include/linux/um_time_source.h").read_text()
    start = header.index("static inline bool uml_tt_product_address")
    helper = header[start : header.index("}", start)]
    # Gateway, slirp host (192.168.1.1) and the public-looking product blocks the
    # run-local namespace DNATs to the gateway (v3.8 F-2b).
    for value in ("0xC0A8FE01U", "0xC0A80101U", "0x68180000U", "0x34540000U", "0x97650000U"):
        assert value in helper
    start = text.index("unsigned int uml_tt_socket_source")
    end = text.index("EXPORT_SYMBOL_GPL(uml_tt_socket_source);", start)
    function = text[start:end]
    assert "uml_tt_product_address(inet_sk(sk)->inet_daddr)" in function
    assert "htons(443)" in function
    assert "htons(80)" in function
    assert "return UML_TT_CONTROLLED;" in function
    print("product gateway sockets are explicitly controlled")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True, type=Path)
    check(parser.parse_args().source)
