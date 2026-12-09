#!/usr/bin/env python3
"""Generate (and optionally sign on macOS) the 1-tap XMUM Attendance Apple Shortcut.

The generated Shortcut runs a compact 3-pass loop:
  1. Reads current Wi-Fi SSID, BSSID, and RSSI.
  2. Passes {attempt, maxAttempts, ssid, bssid, rssi} to Scriptable ("XMUM Attendance").
  3. If Scriptable returns "REFRESH_WIFI", toggles Wi-Fi Off -> On, waits for Student Wi-Fi,
     and loops back so Scriptable RECHECKS the classroom Room-AP before checking in.
  4. Otherwise stops immediately (0 wasted loops when already matched / already signed in / no open class).
"""
from __future__ import annotations

import argparse
import os
import plistlib
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_NAME = "XMUM Attendance"
DEFAULT_MAX_ATTEMPTS = 3
WIFI_WAIT_POLLS = 12

# Deterministic UUIDs keep the generated plist reproducible across runs.
_OUTER_REPEAT_GROUP = "7A2E0101-4B8F-4A10-9C21-000000000001"
_OUTER_REPEAT_END = "7A2E0101-4B8F-4A10-9C21-000000000002"
_SSID_UUID = "7A2E0101-4B8F-4A10-9C21-000000000003"
_BSSID_UUID = "7A2E0101-4B8F-4A10-9C21-000000000004"
_RSSI_UUID = "7A2E0101-4B8F-4A10-9C21-000000000005"
_DICT_UUID = "7A2E0101-4B8F-4A10-9C21-000000000006"
_SCRIPT_UUID = "7A2E0101-4B8F-4A10-9C21-000000000007"
_REFRESH_IF_GROUP = "7A2E0101-4B8F-4A10-9C21-000000000008"
_REFRESH_IF_END = "7A2E0101-4B8F-4A10-9C21-000000000009"
_WAIT_REPEAT_GROUP = "7A2E0101-4B8F-4A10-9C21-000000000010"
_WAIT_REPEAT_END = "7A2E0101-4B8F-4A10-9C21-000000000011"
_POLL_SSID_UUID = "7A2E0101-4B8F-4A10-9C21-000000000012"
_STUDENT_IF_GROUP = "7A2E0101-4B8F-4A10-9C21-000000000013"
_STUDENT_IF_END = "7A2E0101-4B8F-4A10-9C21-000000000014"


def _text_token_string(text: str, attachments: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    val: Dict[str, Any] = {"string": text}
    if attachments:
        val["attachmentsByRange"] = attachments
    return {
        "Value": val,
        "WFSerializationType": "WFTextTokenString",
    }


def _dict_text_item(key: str, value: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "WFItemType": 0,
        "WFKey": _text_token_string(key),
        "WFValue": value,
    }


def _action_output_attachment(output_uuid: str, output_name: str) -> Dict[str, Any]:
    return {
        "Value": {
            "OutputName": output_name,
            "OutputUUID": output_uuid,
            "Type": "ActionOutput",
        },
        "WFSerializationType": "WFTextTokenAttachment",
    }


def _get_wifi_detail_action(detail: str, action_uuid: str) -> Dict[str, Any]:
    return {
        "WFWorkflowActionIdentifier": "is.workflow.actions.getwifi",
        "WFWorkflowActionParameters": {
            "UUID": action_uuid,
            "WFNetworkDetailsNetwork": "Wi-Fi",
            "WFWiFiDetail": detail,
        },
    }


def build_shortcut_dict(
    *,
    script_name: str = SCRIPT_NAME,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    wifi_wait_polls: int = WIFI_WAIT_POLLS,
) -> Dict[str, Any]:
    """Return the complete Apple Shortcuts workflow dictionary ready for binary plist serialization."""
    attempts = max(1, int(max_attempts))
    wait_polls = max(1, int(wifi_wait_polls))

    dict_items = [
        _dict_text_item(
            "attempt",
            _text_token_string(
                "\ufffc",
                {"{0, 1}": {"Type": "Variable", "VariableName": "Repeat Index"}},
            ),
        ),
        _dict_text_item("maxAttempts", _text_token_string(str(attempts))),
        _dict_text_item(
            "ssid",
            _text_token_string(
                "\ufffc",
                {"{0, 1}": {"Type": "ActionOutput", "OutputName": "Network Details", "OutputUUID": _SSID_UUID}},
            ),
        ),
        _dict_text_item(
            "bssid",
            _text_token_string(
                "\ufffc",
                {"{0, 1}": {"Type": "ActionOutput", "OutputName": "Network Details", "OutputUUID": _BSSID_UUID}},
            ),
        ),
        _dict_text_item(
            "rssi",
            _text_token_string(
                "\ufffc",
                {"{0, 1}": {"Type": "ActionOutput", "OutputName": "Network Details", "OutputUUID": _RSSI_UUID}},
            ),
        ),
    ]

    actions: List[Dict[str, Any]] = [
        # Repeat N times (Attempt 1 checks Room AP; Attempt 2+ rechecks Room AP after Wi-Fi refresh)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.repeat.count",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": _OUTER_REPEAT_GROUP,
                "WFControlFlowMode": 0,
                "WFRepeatCount": attempts,
            },
        },
        _get_wifi_detail_action("Network Name", _SSID_UUID),
        _get_wifi_detail_action("BSSID", _BSSID_UUID),
        _get_wifi_detail_action("RSSI", _RSSI_UUID),
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.dictionary",
            "WFWorkflowActionParameters": {
                "UUID": _DICT_UUID,
                "WFItems": {
                    "Value": {"WFDictionaryFieldValueItems": dict_items},
                    "WFSerializationType": "WFDictionaryFieldValue",
                },
            },
        },
        {
            "WFWorkflowActionIdentifier": "dk.simonbs.Scriptable.ParameterizedRunScriptIntent",
            "WFWorkflowActionParameters": {
                "UUID": _SCRIPT_UUID,
                "ShowWhenRun": False,
                "runInApp": False,
                "fileName": script_name,
                "parameter": _action_output_attachment(_DICT_UUID, "Dictionary"),
            },
        },
        # If Script Result == "REFRESH_WIFI" -> toggle Wi-Fi and wait for Student SSID, then loop to recheck AP
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": _REFRESH_IF_GROUP,
                "WFControlFlowMode": 0,
                "WFCondition": 4,
                "WFConditionalActionString": "REFRESH_WIFI",
                "WFInput": {
                    "Type": "Variable",
                    "Variable": _action_output_attachment(_SCRIPT_UUID, "Script Result"),
                },
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.wifi.set",
            "WFWorkflowActionParameters": {
                "OnValue": False,
                "operation": "set",
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.delay",
            "WFWorkflowActionParameters": {"WFDelayTime": 2},
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.wifi.set",
            "WFWorkflowActionParameters": {
                "OnValue": True,
                "operation": "set",
            },
        },
        # Poll up to 12s until Wi-Fi joins Student / Student-5G
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.repeat.count",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": _WAIT_REPEAT_GROUP,
                "WFControlFlowMode": 0,
                "WFRepeatCount": wait_polls,
            },
        },
        _get_wifi_detail_action("Network Name", _POLL_SSID_UUID),
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": _STUDENT_IF_GROUP,
                "WFControlFlowMode": 0,
                "WFCondition": 8,
                "WFConditionalActionString": "Student",
                "WFInput": {
                    "Type": "Variable",
                    "Variable": _action_output_attachment(_POLL_SSID_UUID, "Network Details"),
                },
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": _STUDENT_IF_GROUP,
                "WFControlFlowMode": 1,
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.delay",
            "WFWorkflowActionParameters": {"WFDelayTime": 1},
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": _STUDENT_IF_GROUP,
                "WFControlFlowMode": 2,
                "UUID": _STUDENT_IF_END,
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.repeat.count",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": _WAIT_REPEAT_GROUP,
                "WFControlFlowMode": 2,
                "UUID": _WAIT_REPEAT_END,
            },
        },
        # Let DHCP settle on the new classroom AP before next loop pass rechecks AP
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.delay",
            "WFWorkflowActionParameters": {"WFDelayTime": 2},
        },
        # Otherwise -> stop immediately (signed in / already signed in / no open class / error)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": _REFRESH_IF_GROUP,
                "WFControlFlowMode": 1,
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.exit",
            "WFWorkflowActionParameters": {},
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": _REFRESH_IF_GROUP,
                "WFControlFlowMode": 2,
                "UUID": _REFRESH_IF_END,
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.repeat.count",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": _OUTER_REPEAT_GROUP,
                "WFControlFlowMode": 2,
                "UUID": _OUTER_REPEAT_END,
            },
        },
    ]

    return {
        "WFWorkflowActions": actions,
        "WFWorkflowClientVersion": "2605.0.5",
        "WFWorkflowHasOutputFallback": False,
        "WFWorkflowHasShortcutInputVariables": False,
        "WFWorkflowIcon": {
            "WFWorkflowIconGlyphNumber": 59511,
            "WFWorkflowIconStartColor": 4292093695,
        },
        "WFWorkflowImportQuestions": [],
        "WFWorkflowInputContentItemClasses": [
            "WFAppStoreAppContentItem",
            "WFArticleContentItem",
            "WFContactContentItem",
            "WFDateContentItem",
            "WFEmailAddressContentItem",
            "WFFolderContentItem",
            "WFGenericFileContentItem",
            "WFImageContentItem",
            "WFiTunesProductContentItem",
            "WFLocationContentItem",
            "WFDCMapsLinkContentItem",
            "WFAVAssetContentItem",
            "WFPDFContentItem",
            "WFPhoneNumberContentItem",
            "WFRichTextContentItem",
            "WFSafariWebPageContentItem",
            "WFStringContentItem",
            "WFURLContentItem",
        ],
        "WFWorkflowMinimumClientVersion": 900,
        "WFWorkflowMinimumClientVersionString": "900",
        "WFWorkflowOutputContentItemClasses": [],
        "WFWorkflowTypes": ["NCWidget", "WatchKit"],
    }


def write_shortcut(output_path: Path, *, sign: bool = False, sign_mode: str = "anyone") -> Path:
    """Write the binary plist shortcut, optionally signing it with macOS `shortcuts sign`."""
    data = build_shortcut_dict()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if not sign:
        with open(output_path, "wb") as fh:
            plistlib.dump(data, fh, fmt=plistlib.FMT_BINARY)
        return output_path

    if sys.platform != "darwin":
        raise RuntimeError("Signing .shortcut files requires macOS (`shortcuts sign`).")

    with tempfile.TemporaryDirectory(prefix="xmum-shortcut-") as tmp:
        unsigned_path = Path(tmp) / "unsigned.shortcut"
        with open(unsigned_path, "wb") as fh:
            plistlib.dump(data, fh, fmt=plistlib.FMT_BINARY)
        res = subprocess.run(
            ["shortcuts", "sign", "--mode", sign_mode, "--input", str(unsigned_path), "--output", str(output_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0 or not output_path.is_file():
            raise RuntimeError(res.stderr.strip() or res.stdout.strip() or "shortcuts sign failed")
    try:
        os.chmod(output_path, 0o644)
    except Exception:
        pass
    return output_path


def main(argv: Optional[List[str]] = None) -> int:
    default_out = Path(__file__).resolve().parent / "XMUM-Attendance.shortcut"
    parser = argparse.ArgumentParser(description="Build (and sign on macOS) XMUM-Attendance.shortcut")
    parser.add_argument("--output", "-o", type=Path, default=default_out, help="Output .shortcut path")
    parser.add_argument("--unsigned", action="store_true", help="Write unsigned binary plist instead of signing")
    parser.add_argument("--mode", default="anyone", choices=("anyone", "people-who-know-me"), help="macOS signing mode")
    args = parser.parse_args(argv)
    out = write_shortcut(args.output, sign=not args.unsigned, sign_mode=args.mode)
    print(f"Wrote {out} ({out.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
