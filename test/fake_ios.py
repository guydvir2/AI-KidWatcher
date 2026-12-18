# Stand-in for ios/kg_ios.py in tests: prints a canned result for "scan".
import json, sys
cmd = sys.argv[1]
if cmd == "scan":
    print("backup 50%", file=sys.stderr)
    print(json.dumps({"ok": True, "baseline": True, "seconds": 90, "chats": ["111@s.whatsapp.net"], "messages": [
        {"chatId": "111@s.whatsapp.net", "chatName": "Dana", "isGroup": False, "fromMe": False, "sender": "Dana", "text": "homework?", "ts": 1800000000},
        {"chatId": "222@g.us", "chatName": "Class 7B", "isGroup": True, "fromMe": False, "sender": "Tom", "text": "everyone hates you", "ts": 1800000100},
        {"chatId": "333@s.whatsapp.net", "chatName": "+333", "isGroup": False, "fromMe": False, "sender": "+333", "text": "what is your password", "ts": 1800000200},
    ]}))
else:
    print("error: no USB", file=sys.stderr)
    print(json.dumps({"ok": False, "error": "RuntimeError: No iPhone on USB"}))
    sys.exit(1)
