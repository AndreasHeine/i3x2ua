from __future__ import annotations

import json
from pathlib import Path

from i3x_server.domain.ports.opcua import OpcUaNamespaceInfo
from i3x_server.domain.utils import (
    canonical_namespace_uri,
    canonical_node_id,
    display_name_for_uri,
    expanded_node_id,
    is_null_opcua_type_node_id,
    namespace_display_name,
    namespace_infos_by_uri,
    namespace_uri_for_node_id,
    namespace_uri_from_expanded_node_id,
    normalize_namespace_uri,
    server_name_from_openapi,
)


def _infos() -> list[OpcUaNamespaceInfo]:
    return [
        OpcUaNamespaceInfo(uri="http://opcfoundation.org/UA/", display_name="OPC UA"),
        OpcUaNamespaceInfo(uri="http://example.com/Custom/", display_name="Custom"),
        OpcUaNamespaceInfo(uri="", display_name="Empty"),
    ]


def test_normalize_namespace_uri_trims_slashes_and_case() -> None:
    assert normalize_namespace_uri("  HTTP://Example.com/Path/  ") == "http://example.com/path"


def test_canonical_namespace_uri_returns_matching_original() -> None:
    infos = _infos()
    assert canonical_namespace_uri("http://example.com/custom", infos) == "http://example.com/Custom/"
    assert canonical_namespace_uri("http://does-not-exist", infos) == "http://does-not-exist"


def test_namespace_uri_for_node_id_handles_missing_and_out_of_range_indices() -> None:
    infos = _infos()
    assert namespace_uri_for_node_id("ns=1;i=42", infos) == "http://example.com/Custom/"
    assert namespace_uri_for_node_id("i=42", infos) == "http://opcfoundation.org/UA/"
    assert namespace_uri_for_node_id("ns=99;i=42", infos) == ""


def test_namespace_uri_for_node_id_matches_uppercase_namespace_prefix() -> None:
    infos = _infos()
    assert namespace_uri_for_node_id("NS=1;i=42", infos) == "http://example.com/Custom/"


def test_namespace_uri_for_node_id_only_matches_prefix() -> None:
    """An ID containing ``ns=N`` anywhere (not as a prefix) must not resolve namespace N.

    The unanchored ``re.search`` resolves a namespace index found mid-string; the anchored
    ``re.match`` only resolves a prefix ``ns=N``, mirroring the other node ID helpers.
    """
    infos = _infos()
    # "ns=1" embedded mid-string must NOT resolve namespace 1; it resolves namespace 0.
    assert namespace_uri_for_node_id("i=42 ns=1 suffix", infos) == "http://opcfoundation.org/UA/"


def test_expanded_node_id_covers_supported_variants() -> None:
    infos = _infos()
    assert expanded_node_id("nsu=http://example.com/Custom/;i=42", infos) == "nsu=http://example.com/Custom/;i=42"
    assert expanded_node_id("asset-root", infos) == "asset-root"
    assert expanded_node_id("i=42", infos) == "nsu=http://opcfoundation.org/UA/;i=42"
    assert expanded_node_id("ns=1;i=42", infos) == "nsu=http://example.com/Custom/;i=42"
    assert expanded_node_id("ns=2;i=42", infos) == "ns=2;i=42"
    assert expanded_node_id("ns=99;i=42", infos) == "ns=99;i=42"


def test_expanded_node_id_matches_case_insensitively() -> None:
    """`NS=1;i=42` must expand like `ns=1;i=42`; identifier kinds are canonicalized."""
    infos = _infos()
    assert expanded_node_id("NS=1;i=42", infos) == "nsu=http://example.com/Custom/;i=42"
    assert expanded_node_id("NS=1;I=42", infos) == "nsu=http://example.com/Custom/;i=42"
    assert expanded_node_id("NSU=http://example.com/Custom/;i=42", infos) == "NSU=http://example.com/Custom/;i=42"
    assert expanded_node_id("S=Machine", infos) == "nsu=http://opcfoundation.org/UA/;s=Machine"


def test_namespace_uri_from_expanded_node_id_accepts_uppercase_prefix() -> None:
    assert namespace_uri_from_expanded_node_id("NSU=http://example.com/custom;i=42") == "http://example.com/custom"


def test_canonical_node_id_normalizes_indexed_and_expanded_forms() -> None:
    namespace_uri_by_index = {1: "http://example.com/Custom/"}
    assert canonical_node_id("ns=01;i=0042", namespace_uri_by_index) == "nsu=http://example.com/Custom/;i=42"
    assert canonical_node_id("nsu=http://example.com/Custom/;i=42", namespace_uri_by_index) == (
        "nsu=http://example.com/Custom/;i=42"
    )
    assert canonical_node_id("s=Machine;i=1001", {}) == ("nsu=http://opcfoundation.org/UA/;s=Machine;i=1001")
    assert canonical_node_id("nsu=urn:vendor;g=AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE", {}) == (
        "nsu=urn:vendor;g=aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    )
    assert canonical_node_id("not-a-node-id", {}) is None


def test_namespace_uri_from_expanded_node_id_parses_and_rejects_invalid() -> None:
    assert namespace_uri_from_expanded_node_id("nsu=http://example.com/custom;i=42") == "http://example.com/custom"
    assert namespace_uri_from_expanded_node_id("ns=1;i=42") is None


def test_is_null_opcua_type_node_id_for_all_supported_forms() -> None:
    assert is_null_opcua_type_node_id("i=0") is True
    assert is_null_opcua_type_node_id("NS=3;I=0") is True
    assert is_null_opcua_type_node_id("nsu=http://example.com/Custom/;i=0") is True
    assert is_null_opcua_type_node_id("i=1") is False


def test_namespace_display_name_prefers_server_name_then_uri_fallback() -> None:
    """The shared namespace rule: the server's name wins; an empty one falls back to the URI."""
    with_name = OpcUaNamespaceInfo(uri="http://example.com/Custom/", display_name="Custom")
    assert namespace_display_name(with_name) == "Custom"
    without_name = OpcUaNamespaceInfo(uri="http://example.com/prod_v2", display_name="")
    assert namespace_display_name(without_name) == "PROD V2"
    # A URI with no path tail falls back to the host, exactly like display_name_for_uri.
    no_tail = OpcUaNamespaceInfo(uri="http://example.com/Custom/", display_name="")
    assert namespace_display_name(no_tail) == "Example"


def test_display_name_for_uri_prefers_tail_then_host_fallback() -> None:
    assert display_name_for_uri("http://example.com/custom-equipment") == "Custom Equipment"
    assert display_name_for_uri("http://example.com/prod_v2") == "PROD V2"
    assert display_name_for_uri("http://gateway.example.com") == "Gateway.Example.Com"


def test_namespace_infos_by_uri_indexes_by_exact_uri() -> None:
    infos = _infos()
    indexed = namespace_infos_by_uri(infos)
    assert set(indexed.keys()) == {"http://opcfoundation.org/UA/", "http://example.com/Custom/", ""}
    assert indexed["http://example.com/Custom/"].display_name == "Custom"


def test_server_name_from_openapi_reads_title_and_falls_back() -> None:
    openapi_path = Path(__file__).resolve().parents[1] / "openapi.json"
    backup_text: str | None = openapi_path.read_text(encoding="utf-8") if openapi_path.exists() else None
    try:
        openapi_path.write_text(json.dumps({"info": {"title": "Custom Gateway"}}), encoding="utf-8")
        server_name_from_openapi.cache_clear()
        assert server_name_from_openapi("fallback") == "Custom Gateway"

        openapi_path.write_text(json.dumps({"info": {"title": "   "}}), encoding="utf-8")
        server_name_from_openapi.cache_clear()
        assert server_name_from_openapi("fallback") == "fallback"
    finally:
        if backup_text is None:
            if openapi_path.exists():
                openapi_path.unlink()
        else:
            openapi_path.write_text(backup_text, encoding="utf-8")
        server_name_from_openapi.cache_clear()
