#!/usr/bin/env python3
"""Generate (and optionally sign on macOS) the all-in-one 1-tap XMUM Attendance Apple Shortcut.

The generated Shortcut is completely self-installing (no second setup Shortcut needed):
  1. Checks if Scriptable already has "XMUM Attendance.js" + saved iOS Keychain login.
     - First run: downloads "XMUM Attendance.js" silently and opens it in Scriptable once
       so the user saves their Student ID & CAS password locally in iOS Keychain.
     - Normal runs: local check completes immediately with zero network calls.
  2. Reads current Wi-Fi SSID, BSSID, and RSSI.
  3. Passes {attempt, maxAttempts, ssid, bssid, rssi} to Scriptable ("XMUM Attendance").
  4. If Scriptable returns "REFRESH_WIFI", toggles Wi-Fi Off -> On, waits for Student Wi-Fi,
     and loops back so Scriptable RECHECKS the classroom Room-AP before checking in.
  5. Otherwise stops immediately (0 wasted loops when already matched / already signed in / no open class).
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_NAME = "XMUM Attendance"
DEFAULT_MAX_ATTEMPTS = 3
WIFI_WAIT_POLLS = 12
RAW_SCRIPT_URL = (
    "https://raw.githubusercontent.com/mirkomilmukhtorov/xmum-attendance/"
    "main/mobile/ios/XMUM-Attendance-Scriptable.js"
)
_SETUP_INLINE_UUID = "7A2E0102-4B8F-4A10-9C21-000000000001"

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
_SCRIPT_TEXT_UUID = "7A2E0101-4B8F-4A10-9C21-000000000015"
_POLL_SSID_TEXT_UUID = "7A2E0101-4B8F-4A10-9C21-000000000016"
_BOOTSTRAP_UUID = "7A2E0101-4B8F-4A10-9C21-000000000017"
_BOOTSTRAP_TEXT_UUID = "7A2E0101-4B8F-4A10-9C21-000000000018"
_SETUP_IF_GROUP = "7A2E0101-4B8F-4A10-9C21-000000000019"
_SETUP_IF_END = "7A2E0101-4B8F-4A10-9C21-000000000020"
_SETUP_URL_UUID = "7A2E0101-4B8F-4A10-9C21-000000000021"
_ERR_IF_GROUP = "7A2E0101-4B8F-4A10-9C21-000000000022"
_ERR_IF_END = "7A2E0101-4B8F-4A10-9C21-000000000023"
_INPUT_TEXT_UUID = "7A2E0101-4B8F-4A10-9C21-000000000024"
_HOME_IF_GROUP = "7A2E0101-4B8F-4A10-9C21-000000000025"
_HOME_IF_END = "7A2E0101-4B8F-4A10-9C21-000000000026"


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


def _workflow_icon_dict() -> Dict[str, Any]:
    icon: Dict[str, Any] = {
        "WFWorkflowIconGlyphNumber": 59511,
        "WFWorkflowIconStartColor": 4292093695,
    }
    icon_path = Path(__file__).resolve().parent.parent.parent / "assets" / "icon-180.png"
    if icon_path.is_file():
        icon["WFWorkflowIconImageData"] = icon_path.read_bytes()
    return icon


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
        _dict_text_item("shortcutNotifies", _text_token_string("1")),
        _dict_text_item(
            "source",
            _text_token_string(
                "\ufffc",
                {"{0, 1}": {"Type": "ExtensionInput"}},
            ),
        ),
    ]

    encoded_script = urllib.parse.quote(script_name, safe="")
    bootstrap_js = (
        f"const url = {json.dumps(RAW_SCRIPT_URL)};\n"
        "let fm;\n"
        "try {\n"
        "  fm = FileManager.iCloud();\n"
        "  fm.documentsDirectory();\n"
        "} catch {\n"
        "  fm = FileManager.local();\n"
        "}\n"
        f"const target = fm.joinPath(fm.documentsDirectory(), {json.dumps(f'{script_name}.js')});\n"
        "let installedNow = false;\n"
        "if (!fm.fileExists(target)) {\n"
        "  try {\n"
        "    const req = new Request(url);\n"
        "    req.timeoutInterval = 15;\n"
        "    const code = await req.loadString();\n"
        '    if (!code || !code.startsWith("// Variables used by Scriptable.")) {\n'
        '      throw new Error("invalid");\n'
        "    }\n"
        "    fm.writeString(target, code);\n"
        "    installedNow = true;\n"
        "  } catch {\n"
        "    const n = new Notification();\n"
        '    n.title = "XMUM Attendance";\n'
        '    n.body = "Could not download script. Check your internet connection and tap again.";\n'
        "    await n.schedule().catch(() => {});\n"
        '    Script.setShortcutOutput("ERR_NET");\n'
        "    Script.complete();\n"
        "    return;\n"
        "  }\n"
        "}\n"
        'const hasCreds = Keychain.contains("xmum_att_user") && Keychain.contains("xmum_att_pass");\n'
        'Script.setShortcutOutput(installedNow || !hasCreds ? "NEED_LOGIN" : "READY");\n'
        "Script.complete();\n"
    )

    actions: List[Dict[str, Any]] = [
        # Step 0: Self-install XMUM Attendance.js on first run; instant local check on subsequent runs
        {
            "WFWorkflowActionIdentifier": "dk.simonbs.Scriptable.RunScriptInlineIntent",
            "WFWorkflowActionParameters": {
                "UUID": _BOOTSTRAP_UUID,
                "ShowWhenRun": False,
                "parameter": [],
                "runInApp": False,
                "script": bootstrap_js,
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.detect.text",
            "WFWorkflowActionParameters": {
                "UUID": _BOOTSTRAP_TEXT_UUID,
                "WFInput": _action_output_attachment(_BOOTSTRAP_UUID, "Output"),
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": _SETUP_IF_GROUP,
                "WFControlFlowMode": 0,
                "WFCondition": 99,
                "WFConditionalActionString": "NEED_LOGIN",
                "WFInput": {
                    "Type": "Variable",
                    "Variable": _action_output_attachment(_BOOTSTRAP_TEXT_UUID, "Text"),
                },
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.url",
            "WFWorkflowActionParameters": {
                "UUID": _SETUP_URL_UUID,
                "WFURLActionURL": f"scriptable:///run/{encoded_script}",
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.openurl",
            "WFWorkflowActionParameters": {
                "WFInput": _action_output_attachment(_SETUP_URL_UUID, "URL"),
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.exit",
            "WFWorkflowActionParameters": {},
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": _SETUP_IF_GROUP,
                "WFControlFlowMode": 2,
                "UUID": _SETUP_IF_END,
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": _ERR_IF_GROUP,
                "WFControlFlowMode": 0,
                "WFCondition": 99,
                "WFConditionalActionString": "ERR_NET",
                "WFInput": {
                    "Type": "Variable",
                    "Variable": _action_output_attachment(_BOOTSTRAP_TEXT_UUID, "Text"),
                },
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.exit",
            "WFWorkflowActionParameters": {},
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": _ERR_IF_GROUP,
                "WFControlFlowMode": 2,
                "UUID": _ERR_IF_END,
            },
        },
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
        # Coerce Scriptable output to Text (WFStringContentItem) so `If` string condition binds cleanly on iOS 17/18/26
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.detect.text",
            "WFWorkflowActionParameters": {
                "UUID": _SCRIPT_TEXT_UUID,
                "WFInput": _action_output_attachment(_SCRIPT_UUID, "Output"),
            },
        },
        # If Text contains "REFRESH_WIFI" -> toggle Wi-Fi and wait for Student SSID, then loop to recheck AP
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": _REFRESH_IF_GROUP,
                "WFControlFlowMode": 0,
                "WFCondition": 99,
                "WFConditionalActionString": "REFRESH_WIFI",
                "WFInput": {
                    "Type": "Variable",
                    "Variable": _action_output_attachment(_SCRIPT_TEXT_UUID, "Text"),
                },
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.wifi.set",
            "WFWorkflowActionParameters": {
                "OnValue": 0,
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.delay",
            "WFWorkflowActionParameters": {"WFDelayTime": 2},
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.wifi.set",
            "WFWorkflowActionParameters": {
                "OnValue": 1,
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
            "WFWorkflowActionIdentifier": "is.workflow.actions.detect.text",
            "WFWorkflowActionParameters": {
                "UUID": _POLL_SSID_TEXT_UUID,
                "WFInput": _action_output_attachment(_POLL_SSID_UUID, "Network Details"),
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": _STUDENT_IF_GROUP,
                "WFControlFlowMode": 0,
                "WFCondition": 999,
                "WFConditionalActionString": "Student",
                "WFInput": {
                    "Type": "Variable",
                    "Variable": _action_output_attachment(_POLL_SSID_TEXT_UUID, "Text"),
                },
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
        # Otherwise -> show guaranteed native notification, return to Home Screen if launched from Home icon, then stop
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": _REFRESH_IF_GROUP,
                "WFControlFlowMode": 1,
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.notification",
            "WFWorkflowActionParameters": {
                "WFNotificationActionTitle": script_name,
                "WFNotificationActionBody": _text_token_string(
                    "\ufffc",
                    {"{0, 1}": {"Type": "ActionOutput", "OutputName": "Text", "OutputUUID": _SCRIPT_TEXT_UUID}},
                ),
                "WFNotificationActionSound": False,
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.detect.text",
            "WFWorkflowActionParameters": {
                "UUID": _INPUT_TEXT_UUID,
                "WFInput": {
                    "Value": {"Type": "ExtensionInput"},
                    "WFSerializationType": "WFTextTokenAttachment",
                },
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": _HOME_IF_GROUP,
                "WFControlFlowMode": 0,
                "WFCondition": 99,
                "WFConditionalActionString": "home",
                "WFInput": {
                    "Type": "Variable",
                    "Variable": _action_output_attachment(_INPUT_TEXT_UUID, "Text"),
                },
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.returntohomescreen",
            "WFWorkflowActionParameters": {},
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": _HOME_IF_GROUP,
                "WFControlFlowMode": 2,
                "UUID": _HOME_IF_END,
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
        "WFWorkflowHasShortcutInputVariables": True,
        "WFWorkflowIcon": _workflow_icon_dict(),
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
        "WFWorkflowName": script_name,
        "WFWorkflowOutputContentItemClasses": [],
        "WFWorkflowTypes": ["NCWidget", "WatchKit"],
    }


CHECKIN_SHORTCUT_URL = "https://xmum-att.vercel.app/dl/XMUM%20Attendance.shortcut"


def build_setup_shortcut_dict(
    *,
    script_name: str = SCRIPT_NAME,
    script_url: str = RAW_SCRIPT_URL,
    checkin_shortcut_url: str = CHECKIN_SHORTCUT_URL,
) -> Dict[str, Any]:
    """Return a 1-tap Apple Shortcut that installs XMUM Attendance.js, saves Keychain login, and opens the check-in Shortcut."""
    inline_js = (
        f"const url = {json.dumps(script_url)};\n"
        "const req = new Request(url);\n"
        "req.timeoutInterval = 15;\n"
        "const code = await req.loadString();\n"
        'if (!code || !code.startsWith("// Variables used by Scriptable.")) {\n'
        '  throw new Error("Could not download XMUM Attendance. Check internet connection.");\n'
        "}\n"
        "let fm;\n"
        "try {\n"
        "  fm = FileManager.iCloud();\n"
        "  fm.documentsDirectory();\n"
        "} catch {\n"
        "  fm = FileManager.local();\n"
        "}\n"
        f"const target = fm.joinPath(fm.documentsDirectory(), {json.dumps(f'{script_name}.js')});\n"
        "fm.writeString(target, code);\n"
        'if (!Keychain.contains("xmum_att_user") || !Keychain.contains("xmum_att_pass")) {\n'
        "  const a = new Alert();\n"
        '  a.title = "XMUM Attendance";\n'
        '  a.message = "Saved locally in iOS Keychain.";\n'
        '  a.addTextField("Student ID (e.g. CST2309001)", Keychain.contains("xmum_att_user") ? Keychain.get("xmum_att_user") : "");\n'
        '  a.addSecureTextField("CAS Password", "");\n'
        '  a.addAction("Save & Continue");\n'
        '  a.addCancelAction("Skip");\n'
        "  if ((await a.presentAlert()) === 0) {\n"
        '    const u = (a.textFieldValue(0) || "").trim().toUpperCase();\n'
        '    const p = a.textFieldValue(1) || "";\n'
        "    if (u && p) {\n"
        '      Keychain.set("xmum_att_user", u);\n'
        '      Keychain.set("xmum_att_pass", p);\n'
        "    }\n"
        "  }\n"
        "}\n"
        f"Safari.open({json.dumps(checkin_shortcut_url)});\n"
        "Script.complete();\n"
    )
    return {
        "WFWorkflowActions": [
            {
                "WFWorkflowActionIdentifier": "dk.simonbs.Scriptable.RunScriptInlineIntent",
                "WFWorkflowActionParameters": {
                    "UUID": _SETUP_INLINE_UUID,
                    "ShowWhenRun": False,
                    "parameter": [],
                    "runInApp": True,
                    "script": inline_js,
                },
            }
        ],
        "WFWorkflowClientVersion": "2605.0.5",
        "WFWorkflowHasOutputFallback": False,
        "WFWorkflowHasShortcutInputVariables": True,
        "WFWorkflowIcon": _workflow_icon_dict(),
        "WFWorkflowImportQuestions": [],
        "WFWorkflowInputContentItemClasses": ["WFStringContentItem", "WFURLContentItem"],
        "WFWorkflowMinimumClientVersion": 900,
        "WFWorkflowMinimumClientVersionString": "900",
        "WFWorkflowOutputContentItemClasses": [],
        "WFWorkflowTypes": ["NCWidget", "WatchKit"],
    }


_WEBCLIP_PAYLOAD_UUID = "9D7E5F33-AE5F-404C-BF30-42D5E6F70819"
_WEBCLIP_PROFILE_UUID = "9C5D3F22-1A2B-4C3D-8E4F-20B3C4D5E6F7"
WEBCLIP_LAUNCH_URL = "https://xmum-att.vercel.app/run"
WEBCLIP_HOME_LABEL = "Attendance"


def build_webclip_mobileconfig(
    *,
    label: str = WEBCLIP_HOME_LABEL,
    launch_url: str = WEBCLIP_LAUNCH_URL,
) -> Dict[str, Any]:
    """Return an iOS .mobileconfig Web Clip with an opaque 180x180 RGB icon (no black corners) and crisp Home label."""
    webclip_payload: Dict[str, Any] = {
        "FullScreen": True,
        "IgnoreManifestScope": True,
        "IsRemovable": True,
        "Label": label,
        "PayloadDescription": f"Adds the {SCRIPT_NAME} one-tap icon to your Home Screen.",
        "PayloadDisplayName": f"{SCRIPT_NAME} Home Icon",
        "PayloadEnabled": True,
        "PayloadIdentifier": f"com.xmum.attendance.webclip.{_WEBCLIP_PAYLOAD_UUID}",
        "PayloadType": "com.apple.webClip.managed",
        "PayloadUUID": _WEBCLIP_PAYLOAD_UUID,
        "PayloadVersion": 1,
        "Precomposed": True,
        "URL": launch_url,
    }
    assets_dir = Path(__file__).resolve().parent.parent.parent / "assets"
    icon_path = assets_dir / "icon-ios-180.png"
    if not icon_path.is_file():
        icon_path = assets_dir / "icon-180.png"
    if icon_path.is_file():
        webclip_payload["Icon"] = icon_path.read_bytes()
    return {
        "PayloadContent": [webclip_payload],
        "PayloadDescription": f"Adds the {SCRIPT_NAME} icon and logo straight to your iPhone Home Screen.",
        "PayloadDisplayName": SCRIPT_NAME,
        "PayloadEnabled": True,
        "PayloadIdentifier": "com.xmum.attendance.profile",
        "PayloadOrganization": SCRIPT_NAME,
        "PayloadRemovalDisallowed": False,
        "PayloadType": "Configuration",
        "PayloadUUID": _WEBCLIP_PROFILE_UUID,
        "PayloadVersion": 1,
    }


def write_webclip_mobileconfig(output_path: Path) -> Path:
    """Write the XML plist iOS .mobileconfig Home Screen icon profile."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "wb") as fh:
        plistlib.dump(build_webclip_mobileconfig(), fh, fmt=plistlib.FMT_XML)
    try:
        os.chmod(output_path, 0o644)
    except Exception:
        pass
    return output_path


def write_shortcut(
    output_path: Path,
    *,
    sign: bool = False,
    sign_mode: str = "anyone",
    workflow_dict: Optional[Dict[str, Any]] = None,
) -> Path:
    """Write the binary plist shortcut, optionally signing it with macOS `shortcuts sign`."""
    data = workflow_dict if workflow_dict is not None else build_shortcut_dict()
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
    ios_dir = Path(__file__).resolve().parent
    default_out = ios_dir / "XMUM-Attendance.shortcut"
    parser = argparse.ArgumentParser(description="Build (and sign on macOS) XMUM Attendance iOS Shortcuts")
    parser.add_argument("--output", "-o", type=Path, default=default_out, help="Output .shortcut path")
    parser.add_argument("--setup", action="store_true", help="Build the 1-tap Scriptable installer Shortcut")
    parser.add_argument("--webclip", action="store_true", help="Build the iOS Home Screen icon .mobileconfig profile")
    parser.add_argument("--all", action="store_true", help="Build check-in Shortcut, installer Shortcut, and Home Screen Web Clip")
    parser.add_argument("--unsigned", action="store_true", help="Write unsigned binary plist instead of signing")
    parser.add_argument("--mode", default="anyone", choices=("anyone", "people-who-know-me"), help="macOS signing mode")
    args = parser.parse_args(argv)
    if args.all:
        out_main = write_shortcut(ios_dir / "XMUM-Attendance.shortcut", sign=not args.unsigned, sign_mode=args.mode)
        out_setup = write_shortcut(
            ios_dir / "XMUM-Attendance-Setup.shortcut",
            sign=not args.unsigned,
            sign_mode=args.mode,
            workflow_dict=build_setup_shortcut_dict(),
        )
        out_clip = write_webclip_mobileconfig(ios_dir / "XMUM-Attendance.mobileconfig")
        print(f"Wrote {out_main} ({out_main.stat().st_size} bytes)")
        print(f"Wrote {out_setup} ({out_setup.stat().st_size} bytes)")
        print(f"Wrote {out_clip} ({out_clip.stat().st_size} bytes)")
        return 0
    if args.webclip:
        target = (ios_dir / "XMUM-Attendance.mobileconfig") if args.output == default_out else args.output
        out_clip = write_webclip_mobileconfig(target)
        print(f"Wrote {out_clip} ({out_clip.stat().st_size} bytes)")
        return 0
    wf = build_setup_shortcut_dict() if args.setup else build_shortcut_dict()
    target = (ios_dir / "XMUM-Attendance-Setup.shortcut") if (args.setup and args.output == default_out) else args.output
    out = write_shortcut(target, sign=not args.unsigned, sign_mode=args.mode, workflow_dict=wf)
    print(f"Wrote {out} ({out.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
