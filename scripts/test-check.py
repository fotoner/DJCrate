#!/usr/bin/env python3
"""합성 명령만으로 검사 스크립트의 실패·파이프·취소·로그 보존을 확인한다."""
import json
import os
import re
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time

SOURCE = Path(__file__).with_name("check.sh")
IMPORTS = Path(__file__).with_name("check-imports.py")
AFFECTED = Path(__file__).with_name("affected-tests.py")
CASES = {
    "debug-fail": 23, "release-fail": 24, "translation-fail": 25,
    "test-fail": 26, "coverage-fail": 27, "pipe-fail": 28,
    "low-coverage": 1, "empty-coverage": 1, "missing-write-file": 1, "write-subfolder": 0,
    "missing-write-name": 1, "missing-write-gate": 1, "missing-usb-write": 1, "few-write-files": 1, "ok": 0, "split-output": 0, "empty-output": 0, "partial-output": 0,
    "term": 143, "int": 130, "int-group": 130,
    "user-folder-write": 4, "log-folder-write": 4, "app-running-write": 0,
    "preferences-leak": 4, "preferences-leak-app-running": 4, "preferences-other-run": 0,
    "live-library-write": 3, "stale-profile": 1,
    # 전체 검사도 문서·훅 검사를 돈다(H3c: 시험 재료 폴더를 옮겨 rules paths가 깨졌는데 전체 검사가 통과했다).
    "docs-fail": 31, "harness-fail": 32, "prose-fail": 33,
    # 끝 요약에 옮기는 오류 줄에서 터미널 색·링크 시퀀스를 지운다(로그 원문은 그대로).
    "ansi-fail": 29,
}
# 화면에 원래 명령 출력을 그대로 흘리는(DJC_CHECK_VERBOSE=1) 경우. 기본은 요약 줄·실패 줄만 화면에 낸다.
VERBOSE_CASES = {"split-output", "partial-output"}
# 시험이 사용자 환경설정 폴더에 시험 설정 파일(plist)을 남기는 경우(adv4 T6). 이번 실행 접두사만 실패로 센다.
PREFERENCE_LEAKS = {
    "preferences-leak": "{prefix}deck.leak.plist",
    "preferences-leak-app-running": "{prefix}deck.leak.plist",
    "preferences-other-run": "djc-test-OTHER1-deck.leak.plist",
}
# 시험이 DJCrate 사용자 폴더·로그 폴더에 쓰는 경우(#218). 합성 HOME 아래만 쓴다.
LEAKS = {
    "user-folder-write": "Library/Application Support/DJCrate/waveforms/leak.json",
    "log-folder-write": "Library/Logs/DJCrate/audio.log",
    "app-running-write": "Library/Application Support/DJCrate/loudness.json",
}
CANCELLATIONS = {"term", "int", "int-group"}
DEBUG = "build --build-tests --enable-code-coverage"
RELEASE = "build -c release --product DJCrate"
TRANSLATIONS = "scripts/i18n.swift check --enable-code-coverage --skip-build"
TEST = "test --skip-build --enable-code-coverage"
QUICK = TEST + " --filter SampleTests"
STRESS = TEST + " --filter CipherColdOpenTests"
USB_SELFTEST = TEST + " --filter UsbSelfTestScenarioCapture"
RELEASE_LATER = "릴리스 빌드는 릴리스 검사에서"
PARTITIONS = {
    "coverage-only": (["--coverage"], "ok", 0, [DEBUG, TRANSLATIONS, TEST]),
    "release-only": (["--release"], "ok", 0, [RELEASE]),
    "coverage-no-release": (["--coverage"], "release-fail", 0, [DEBUG, TRANSLATIONS, TEST]),
    "coverage-debug-fail": (["--coverage"], "debug-fail", 23, [DEBUG]),
    "coverage-translation-fail": (["--coverage"], "translation-fail", 25, [DEBUG, TRANSLATIONS]),
    "coverage-test-fail": (["--coverage"], "test-fail", 26, [DEBUG, TRANSLATIONS, TEST]),
    "coverage-threshold-fail": (["--coverage"], "low-coverage", 1, [DEBUG, TRANSLATIONS, TEST]),
    "release-build-fail": (["--release"], "release-fail", 24, [RELEASE]),
    "invalid-mode": (["--unknown"], "ok", 2, []),
    "extra-argument": (["--coverage", "--release"], "ok", 2, []),
    "quick-only": (["--quick", "--filter", "SampleTests"], "ok", 0, [DEBUG, QUICK]),
    "quick-no-release": (["--quick", "--filter", "SampleTests"], "release-fail", 0, [DEBUG, QUICK]),
    "quick-no-translations": (["--quick", "--filter", "SampleTests"], "translation-fail", 0, [DEBUG, QUICK]),
    "quick-no-coverage-report": (["--quick", "--filter", "SampleTests"], "coverage-fail", 0, [DEBUG, QUICK]),
    "quick-debug-fail": (["--quick", "--filter", "SampleTests"], "debug-fail", 23, [DEBUG]),
    "quick-test-fail": (["--quick", "--filter", "SampleTests"], "test-fail", 26, [DEBUG, QUICK]),
    "quick-pipe-fail": (["--quick", "--filter", "SampleTests"], "pipe-fail", 28, [DEBUG]),
    "quick-zero-tests": (["--quick", "--filter", "SampleTests"], "zero-tests", 1, [DEBUG, QUICK]),
    "quick-all-skipped": (["--quick", "--filter", "SampleTests"], "all-skipped", 1, [DEBUG, QUICK]),
    "quick-no-test-summary": (["--quick", "--filter", "SampleTests"], "no-test-summary", 1, [DEBUG, QUICK]),
    "quick-regex": (["--quick", "--filter", "SampleTests|OtherTests/edge.*"], "ok", 0,
                    [DEBUG, TEST + " --filter SampleTests|OtherTests/edge.*"]),
    "quick-dirty-metadata": (["--quick", "--filter", "SampleTests"], "dirty", 0, [DEBUG, QUICK]),
    "quick-repeat": (["--quick", "--filter", "SampleTests"], "repeat", 0, [DEBUG, QUICK]),
    "quick-no-reuse-first": (["--no-reuse", "--quick", "--filter", "SampleTests"], "ok", 0, [DEBUG, QUICK]),
    "quick-no-reuse-twice": (["--quick", "--filter", "SampleTests", "--no-reuse", "--no-reuse"], "ok", 2, []),
    "stress-repeat": (["--stress"], "repeat", 0, [DEBUG, STRESS]),
    "quick-missing-filter": (["--quick"], "ok", 2, []),
    "quick-missing-value": (["--quick", "--filter"], "ok", 2, []),
    "quick-empty-filter": (["--quick", "--filter", ""], "ok", 2, []),
    "quick-whitespace-filter": (["--quick", "--filter", " \t"], "ok", 2, []),
    "quick-option-value": (["--quick", "--filter", "--stress"], "ok", 2, []),
    "quick-extra-value": (["--quick", "--filter", "SampleTests", "OtherTests"], "ok", 2, []),
    "full-filter": (["--filter", "SampleTests"], "ok", 2, []),
    "stress-only": (["--stress"], "ok", 0, [DEBUG, STRESS]),
    "stress-zero-tests": (["--stress"], "zero-tests", 1, [DEBUG, STRESS]),
    "stress-fail": (["--stress"], "test-fail", 26, [DEBUG, STRESS]),
    "stress-extra-filter": (["--stress", "--filter", "SampleTests"], "ok", 2, []),
    "quick-stress-env-invalid": (["--quick", "--filter", "SampleTests"], "stress-env-invalid", 2, []),
    "full-stress-env-invalid": ([], "stress-env-invalid", 2, []),
    "stress-env-invalid": (["--stress"], "stress-env-invalid", 2, []),
    "stress-env-empty": (["--stress"], "stress-env-empty", 2, []),
    "stress-env-zero": (["--stress"], "stress-env-zero", 0, [DEBUG, STRESS]),
    "quick-env-zero": (["--quick", "--filter", "SampleTests"], "stress-env-zero", 0, [DEBUG, QUICK]),
    # 진행 줄 서브셸의 자식을 pgrep이 못 찾아도(경쟁) 고아 sleep이 출력 파이프를 붙들지 않는다(P1-5).
    "quick-pulse-orphan": (["--quick", "--filter", "SampleTests"], "pulse-orphan", 0, [DEBUG, QUICK]),
}


# 합성 저장소의 패키지 타깃(이름, 종류, 경로 — None이면 Sources/<이름>·Tests/<이름>). 모듈 경계 검사가 dump-package로 읽는다.
PREPARE_TARGETS = [
    *((name, "regular", None) for name in ("DJCDomain", "DJCEnvironment", "DJCApplication", "RekordboxKit", "DJCStorage",
                                           "DJCAnalysis", "DJCLink", "DJCAdapters", "DJCrate", "djc")),
    ("DJCrateExecutable", "executable", None), ("djcExecutable", "executable", None),
    ("DJCTestKit", "regular", "Tests/Support/Kit"), ("RekordboxFixtures", "regular", "Tests/Support/Fixtures"),
    ("PortTestKit", "regular", "Tests/Support/Ports"),
    *((name, "test", None) for name in ("DJCDomainTests", "RekordboxKitTests", "DJCAnalysisTests", "DJCLinkTests", "DJCStorageTests",
                                        "DJCApplicationTests", "DJCAdaptersTests", "djcTests", "DJCrateTests")),
]
SQLCIPHER_PRODUCT = {"product": ["SQLCipher", "SQLCipher.swift", None, None]}


_IMPORT_RULES_CACHE = None


def import_rules():
    """실제 check-imports.py의 예외 목록(합성 저장소의 자리 채움에 쓴다)"""
    global _IMPORT_RULES_CACHE
    if _IMPORT_RULES_CACHE is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("check_imports", IMPORTS)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _IMPORT_RULES_CACHE = module
    return _IMPORT_RULES_CACHE


def package_dump(targets):
    out = []
    for name, kind, path in targets:
        dependencies = [SQLCIPHER_PRODUCT] if name in {"RekordboxKit", "RekordboxFixtures"} else []
        target = {"name": name, "type": kind, "dependencies": dependencies}
        if path:
            target["path"] = path
        out.append(target)
    return json.dumps({"name": "DJCrate", "targets": out})


def prepare(root):
    (root / "scripts").mkdir()
    (root / "bin").mkdir()
    (root / ".build/out/Products/Debug/FakeTests.xctest/Contents/MacOS").mkdir(parents=True)
    for bundle in ("DJCDomainTests", "RekordboxKitTests", "djcTests", "DJCApplicationTests"):
        (root / f".build/out/Products/Debug/{bundle}.xctest/Contents/MacOS").mkdir(parents=True)
        (root / f".build/out/Products/Debug/{bundle}.xctest/Contents/MacOS/{bundle}").write_text("합성 실행 파일")
    # 앱 시험 번들이 링크하는 프레임워크(#270). 시험 타깃을 빌드하면 지워질 수 있다.
    (root / ".build/out/Products/Debug/Sparkle.framework").mkdir(parents=True)
    (root / "fake-index").write_text("합성 index")
    (root / ".build/out/Products/Debug/codecov").mkdir(parents=True)
    (root / ".build/out/Products/Debug/codecov/default.profdata").write_text("이전 실행의 프로파일")
    (root / "tree.txt").write_text("a" * 40 + "\n")
    shutil.copy(SOURCE, root / "scripts/check.sh")
    shutil.copy(IMPORTS, root / "scripts/check-imports.py")
    shutil.copy(AFFECTED, root / "scripts/affected-tests.py")
    (root / "scripts/import-debt.txt").write_text("# 빚 없음\n")
    # 모듈 경계 검사의 이름 예외(조립 지점 파일)·넓은 예외 폴더는 있어야 하고, 폴더 예외가 허용한 import는 쓰여야 한다(자리 채움).
    rules = import_rules()
    for relative in rules.ASSEMBLY_FILES:
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text("import Foundation\n")
    for relative in (name for listed in rules.EXTERNAL_FILES.values() for name in listed):
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text("import Foundation\n")
    for folder, modules in rules.BROAD_FOLDERS.items():
        (root / folder).mkdir(parents=True, exist_ok=True)
        (root / folder / "Placeholder.swift").write_text("".join(f"import {name}\n" for name in sorted(modules)))
    # 쓰기 입구 호출처(SAFE-4·USB-7)의 고정 파일은 있어야 하고 허용한 입구를 불러야 한다(자리 채움).
    for group in rules.WRITE_ENTRY_GROUPS:
        for relative, entries in group["files"].items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            head = path.read_text() if path.exists() else "import Foundation\n"
            path.write_text(head + "".join(f"_ = try {call}()\n" for call in entries or group["entries"]))
    # 모듈 경계 검사가 타깃 이름·경로를 읽는 합성 패키지(dump-package는 가짜 swift가 dump.json을 낸다).
    (root / "Package.swift").write_text("// 합성 패키지\n")
    (root / "dump.json").write_text(package_dump(PREPARE_TARGETS))
    # 전체 검사가 함께 도는 문서·훅 검사(가짜): 부른 인자를 light-calls.txt에 남기고 CASE에 따라 실패한다.
    for name, code, failing in (("check-docs.py", 31, "docs-fail"), ("check-prose.py", 33, "prose-fail"),
                                ("test-harness.py", 32, "harness-fail")):
        (root / "scripts" / name).write_text(
            "import os, sys\n"
            f"open('light-calls.txt', 'a').write(' '.join(['{name}', *sys.argv[1:]]) + '\\n')\n"
            f"print('{name} 합성 출력')\n"
            f"sys.exit({code} if os.environ.get('CASE') == '{failing}' else 0)\n")
    (root / "bin/swift").write_text(f"#!{sys.executable}\n" + (r'''
import json, os, pathlib, subprocess, sys, time
args = sys.argv[1:]
mode = os.environ["CASE"]
root = pathlib.Path.cwd()
if args[:2] == ["package", "dump-package"]:
    print((root / "dump.json").read_text())
    sys.exit(0)
with open("env.txt", "a") as log:
    log.write(os.environ.get("DJC_HOME", "unset") + "\t" + os.environ.get("DJC_REKORDBOX_DIR", "unset") + "\n")
with open("calls.txt", "a") as log:
    log.write(" ".join(args) + "\n")
with open("stress-env.txt", "a") as log:
    log.write(os.environ.get("DJC_CIPHER_STRESS", "unset") + "\n")
with open("defaults-prefix.txt", "a") as log:
    log.write(os.environ.get("DJC_TEST_DEFAULTS_PREFIX", "unset") + "\n")
if args[0] == "test":
    with open("kdf-env.txt", "a") as log:
        log.write(os.environ.get("DJC_CHECK_TEST_KDF", "unset") + "\n")
    with open("usb-scratch-env.txt", "a") as log:
        log.write(os.environ.get("DJC_USB_SELFTEST_SCRATCH", "unset") + "\n")
    if args[-2:] == ["--filter", "UsbSelfTestScenarioCapture"]:
        scratch = pathlib.Path(os.environ["DJC_USB_SELFTEST_SCRATCH"])
        assert scratch.is_absolute() and scratch.is_dir() and not list(scratch.iterdir()), scratch
        print("USB 시험 통과 · 합성")
        if mode != "usb-migration-missing":
            print("USB 시험 옮기기 통과 · 합성")
        if mode != "usb-detach-missing":
            print("USB 시험 분리 확인 · 합성")
        print("✔ Test scenario() passed after 0.1 seconds.")
        sys.exit(0)
# SwiftPM 모델(#270): 빌드 타깃마다 번들을 만들고, --skip-build 시험은 필터와 상관없이 패키지의 모든 시험 번들을 열어 본다.
# 타깃을 하나씩 빌드하면 그 타깃이 쓰지 않는 Sparkle.framework를 지울 수 있다(SPARKLE_REMOVERS에 든 타깃). 앱 시험 번들이 그것을 링크한다.
if os.environ.get("SWIFTPM_ALL_BUNDLES") == "1":
    import shutil
    products = root / ".build/out/Products/Debug"
    sparkle = products / "Sparkle.framework"
    tests = [t["name"] for t in json.loads((root / "dump.json").read_text())["targets"] if t["type"] == "test"]
    if args[0] == "build" and "-c" not in args:
        if "--build-tests" in args:
            for name in tests:
                (products / f"{name}.xctest/Contents/MacOS").mkdir(parents=True, exist_ok=True)
                (products / f"{name}.xctest/Contents/MacOS/{name}").write_text("합성 실행 파일")
            sparkle.mkdir(parents=True, exist_ok=True)
        elif "--target" in args:
            target = args[args.index("--target") + 1]
            if target in tests:
                (products / f"{target}.xctest/Contents/MacOS").mkdir(parents=True, exist_ok=True)
                (products / f"{target}.xctest/Contents/MacOS/{target}").write_text("합성 실행 파일")
            if target == "DJCrateTests":
                sparkle.mkdir(parents=True, exist_ok=True)
            elif target in os.environ.get("SPARKLE_REMOVERS", "").split(","):
                shutil.rmtree(sparkle, ignore_errors=True)
        else:
            sparkle.mkdir(parents=True, exist_ok=True)
    if args[0] == "test" and "--skip-build" in args:
        for name in tests:
            if not (products / f"{name}.xctest/Contents/MacOS/{name}").is_file():
                print(f"error: {products}/{name}.xctest doesn't exist in file system", flush=True)
                sys.exit(1)
        if "DJCrateTests" in tests and not sparkle.is_dir():
            print(f"error: terminated(1): swiftpm-xctest-helper {products}/DJCrateTests.xctest output:\n"
                  "    error: Library not loaded: @rpath/Sparkle.framework/Versions/B/Sparkle", flush=True)
            sys.exit(1)
if mode == "pulse-orphan" and args[0] == "build":
    time.sleep(1.5)
if mode == "build-silent" and args[0] == "build":
    time.sleep(3)
if mode == "test-silent" and args[0] == "test":
    time.sleep(3)
if mode == "test-stall" and args[0] == "test":
    # 시험 하나는 끝나고 나머지는 시작만 한 채 멈춘다(DJCrateTests가 출력 없이 30분 제한까지 갔다).
    for line in ("◇ Test run started.", "◇ Suite 합성Suite started.", "◇ Test 끝난_시험() started.",
                 "✔ Test 끝난_시험() passed after 0.1 seconds.", "◇ Test 멈춘_시험() started.",
                 '◇ Test "표시 이름 시험" started.', '✘ Test "표시 이름 시험" recorded an issue at A.swift:1:1: 합성 문제',
                 "Test Case '-[DJCrateTests.OldTests testHang]' started."):
        print(line, flush=True)
    # TERM을 무시하는 자식: 멈춤 감시가 5초 뒤 KILL로 끝내야 한다
    child = subprocess.Popen([sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"])
    (root / "child.pid").write_text(str(child.pid))
    child.wait()
if args[0] == "test" and "--enable-code-coverage" in args and mode != "stale-profile":
    profile = root / ".build/out/Products/Debug/codecov/default.profdata"
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text("합성 프로파일")
if args[0] == "test" and mode == "tree-moves":
    (root / "tree.txt").write_text("b" * 40 + "\n")
if args[0] == "build" and "-c" not in args:
    if mode == "empty-output":
        sys.exit(0)
    if mode == "partial-output":
        os.write(1, b"stdout\n")
        os.write(2, b"stderr\n")
        os.write(1, "개행 없는 마지막".encode())
        sys.exit(0)
print("합성 출력: " + " ".join(args), flush=True)
if mode == "debug-fail" and args[0] == "build" and "-c" not in args:
    flag = root / "failed-once"
    if not flag.exists():
        flag.touch()
        sys.exit(23)
if mode == "split-output" and args[0] == "build" and "-c" not in args:
    os.write(1, b"\xe2")
    time.sleep(0.3)
    os.write(1, b"\x98\x83\n")
if mode == "release-fail" and "-c" in args:
    sys.exit(24)
if mode == "ansi-fail" and args[0] == "build" and "-c" not in args:
    print("/x/UsbWriteHost.swift:65:69: \x1b[1;31merror: \x1b[1;39mmissing import of 'DJCStorage'\x1b[0;0m "
          "[#\x1b]8;;https://docs.swift.org/x\x1b\\MemberImportVisibility\x1b]8;;\x1b\\]", flush=True)
    print("   \x1b[0;36m|\x1b[0;0m `- \x1b[1;31merror: \x1b[1;39mclass property\x1b[0;0m", flush=True)
    sys.exit(29)
if mode == "translation-fail" and args[0] == "scripts/i18n.swift":
    sys.exit(25)
if mode in ("term", "int", "int-group") and args[0] == "build":
    child = subprocess.Popen(["/bin/sleep", "60"])
    (root / "child.pid").write_text(str(child.pid))
    print("취소 전 출력", flush=True)
    child.wait()
if args[0] == "test":
    leaks = json.loads(os.environ["LEAKS"])
    preference_leaks = json.loads(os.environ["PREFERENCE_LEAKS"])
    if mode in preference_leaks:
        name = preference_leaks[mode].format(prefix=os.environ["DJC_TEST_DEFAULTS_PREFIX"])
        leak = pathlib.Path(os.environ["HOME"]) / "Library/Preferences" / name
        leak.parent.mkdir(parents=True, exist_ok=True)
        leak.write_text("<plist/>")
    if mode in leaks:
        leak = pathlib.Path(os.environ["HOME"]) / leaks[mode]
        leak.parent.mkdir(parents=True, exist_ok=True)
        with open(leak, "a") as file:
            file.write("시험이 쓴 줄\n")
    if mode == "live-library-write":
        with open(pathlib.Path(os.environ["HOME"]) / "Library/Pioneer/rekordbox/master.db", "a") as file:
            file.write("시험이 쓴 바이트")
    if mode == "fail-once" and not (root / "failed-test-once").exists():
        (root / "failed-test-once").touch()
        print("error: 한 번만 실패", flush=True)
        sys.exit(26)
    if mode == "test-fail":
        print("✔ Test 통과한_시험() passed after 0.1 seconds.", flush=True)
        print("✘ Test 실패한_시험() recorded an issue at FooTests.swift:3:5: Expectation failed: 1 == 2", flush=True)
        print("error: 합성 테스트 실패", flush=True)
        sys.exit(26)
    if mode == "zero-tests":
        print("✔ Test run with 0 tests passed after 0.1 seconds.")
        sys.exit(0)
    if mode == "no-test-summary":
        sys.exit(0)
    if mode == "all-skipped":
        print("↷ Test synthetic() skipped.")
        print("✔ Test run with 1 test passed after 0.1 seconds.")
        sys.exit(0)
    print("✔ Test synthetic() passed after 0.1 seconds.")
    print("✔ Test run with 1 test passed after 0.1 seconds.")
'''))
    # 가짜 git: 바뀐 파일은 CHANGED(줄바꿈으로 나눔), 작업 트리 해시는 tree.txt. 부른 인자는 git-calls.txt에 남긴다.
    (root / "bin/git").write_text('''#!/bin/sh
echo "$*" >> git-calls.txt
case "$1" in
    rev-parse)
        if [ "$2" = --git-path ]; then echo "$PWD/fake-index"; else echo synthetic-head; fi ;;
    status) [ "$CASE" = dirty ] && echo ' M scripts/check.sh' ;;
    merge-base) echo synthetic-base ;;
    diff) [ "$2" = --name-only ] && [ -n "$CHANGED" ] && printf '%s\\n' "$CHANGED" ;;
    write-tree) cat "$PWD/tree.txt" ;;
esac
exit 0
''')
    (root / "bin/xcrun").write_text(r'''#!/bin/sh
echo "$*" >> xcrun-calls.txt
# llvm-profdata merge(나눈 실행의 커버리지 합치기): 받은 프로파일 이름을 -o 파일에 적는다.
if [ "$1" = llvm-profdata ]; then
    [ "$CASE" = profdata-fail ] && exit 35
    out="" inputs=""
    shift 2
    while [ $# -gt 0 ]; do
        case "$1" in -o) out=$2; shift ;; -sparse) ;; *) inputs="$inputs $(cat "$1")" ;; esac
        shift
    done
    echo "합친 프로파일:$inputs" > "$out"
    exit 0
fi
[ "$CASE" = coverage-fail ] && exit 27
[ "$CASE" = empty-coverage ] && exit 0
if [ "$CASE" = low-coverage ]; then missed=99; else missed=5; fi
# 쓰기 그룹(정규식 이름 5종·Usb/Write/·쓰기 관문 포트 정의와 실제 구현·USB 쓰기 어댑터, 모두 66개). 파일을 다른 타깃·폴더로 옮기거나 지운 보고는
# 정규식에서 조용히 빠지면 안 되고, 허용한 하위 폴더(Write/)로 옮긴 보고는 통과한다.
writer=RekordboxKit/RekordboxWriter.swift usb=RekordboxKit/Usb/Write/UsbWriter.swift
grid=RekordboxKit/RekordboxGridWriter.swift gate=DJCAdapters/Reflection/RekordboxWriteGate+Live.swift usbdir=RekordboxKit/Usb/Write
port=DJCApplication/Reflection/RekordboxWriteGate.swift usbgate=DJCAdapters/Usb/UsbLibraryEngine+Writer.swift
fillers=56
[ "$CASE" = write-subfolder ] && writer=RekordboxKit/Write/RekordboxWriter.swift
[ "$CASE" = missing-write-file ] && usb=DJCApplication/Usb/UsbWriter.swift
[ "$CASE" = missing-write-name ] && grid=RekordboxKit/Grid/RekordboxGridWriter.swift
[ "$CASE" = missing-write-gate ] && gate=DJCAdapters/Write/RekordboxWriteGate+Live.swift
[ "$CASE" = few-write-files ] && fillers=54
if [ "$CASE" = missing-usb-write ]; then usb=RekordboxKit/Usb/UsbWriter.swift usbdir=RekordboxKit/Usb/Writing; fi
for file in "$writer" RekordboxKit/RekordboxWriter+Cues.swift RekordboxKit/RekordboxTrackWriter.swift "$grid" \
            RekordboxKit/RekordboxCompatibility.swift RekordboxKit/RekordboxTrackAdd.swift "$usb" "$port" "$gate" "$usbgate"; do
    printf '%s 0 0 0 0 0 0 100 %s 95%%\n' "$file" "$missed"
done
i=1
while [ $i -le $fillers ]; do
    printf '%s/Usb%02d.swift 0 0 0 0 0 0 100 %s 95%%\n' "$usbdir" $i "$missed"
    i=$((i + 1))
done
printf 'DJCDomain/Cue.swift 0 0 0 0 0 0 100 %s 95%%\n' "$missed"
''')
    (root / "bin/tee").write_text('''#!/bin/sh
# 모듈 경계·문서·훅·시험 지도 단계는 지나 보내고 빌드 단계의 파이프에서 실패한다.
case "$1" in *imports.log|*docs.log|*prose.log|*harness.log|*test-map.log) ;; *) [ "$CASE" = pipe-fail ] && exit 28 ;; esac
exec /usr/bin/tee "$@"
''')
    (root / "bin/sleep").write_text('''#!/bin/sh
if [ "$CASE" = split-output ] && [ "$1" = 60 ]; then
    exec /bin/sleep 0.1
fi
exec /bin/sleep "$@"
''')
    # 가짜 sample: 부른 인자를 sample-calls.txt에 남기고 -file 자리에 합성 스택을 쓴다.
    (root / "bin/sample").write_text('''#!/bin/sh
echo "$*" >> sample-calls.txt
out=""
while [ $# -gt 0 ]; do
    if [ "$1" = -file ]; then out=$2; fi
    shift
done
[ -n "$out" ] && printf 'Call graph:\\n    합성_스택\\n\\nSort by top of stack, same collapsed (when >= 5):\\n        합성_멈춘_함수  (in 합성) 5\\n' > "$out"
exit 0
''')
    (root / "bin/pgrep").write_text('''#!/bin/sh
# pulse-orphan: 자식 찾기(-P)가 자식을 못 보는 경쟁을 흉내 낸다.
if [ "$1" = -P ] && [ "$CASE" = pulse-orphan ]; then exit 1; fi
if [ "$1" = -f ]; then
    case "$CASE" in app-running-write|preferences-leak-app-running) echo 4242; exit 0 ;; esac
    exit 1
fi
exec /usr/bin/pgrep "$@"
''')
    # 합성 HOME: 실제 사용자 폴더를 보지도 쓰지도 않고, 이미 있는 사용자 파일은 그대로 두는 경우를 함께 본다.
    existing = root / "home/Library/Application Support/DJCrate/cue-drafts/existing.json"
    existing.parent.mkdir(parents=True)
    existing.write_text("{}")
    # 이전 실행·다른 작업자가 남긴 시험 설정 파일은 이번 실행의 실패로 세지 않는다.
    old_leak = root / "home/Library/Preferences/djc-test-0A1B2C3D-0000-0000-0000-000000000000.plist"
    old_leak.parent.mkdir(parents=True)
    old_leak.write_text("<plist/>")
    # 합성 "실제 rekordbox 라이브러리": 검사 전후 지문을 비교하는 대상(바뀌면 종료 코드 3).
    live = root / "home/Library/Pioneer/rekordbox/master.db"
    live.parent.mkdir(parents=True)
    live.write_text("라이브 DB")
    for executable in (root / "bin").iterdir():
        executable.chmod(0o755)


def check_case(case, expected):
    with tempfile.TemporaryDirectory(prefix="djc-check-contract-") as directory:
        root = Path(directory)
        prepare(root)
        env = dict(os.environ, PATH=str(root / "bin") + ":" + os.environ["PATH"], CASE=case, HOME=str(root / "home"),
                   LEAKS=json.dumps(LEAKS), PREFERENCE_LEAKS=json.dumps(PREFERENCE_LEAKS))
        for name in ("DJC_TEST_DEFAULTS_PREFIX", "DJC_CHECK_LOG_ROOT", "DJC_CIPHER_STRESS", "DJC_CHECK_VERBOSE",
                     "DJC_HOME", "DJC_REKORDBOX_DIR", "DJC_USB_SELFTEST_SCRATCH", "GITHUB_ACTIONS"):
            env.pop(name, None)
        if case in VERBOSE_CASES:
            env["DJC_CHECK_VERBOSE"] = "1"
        with (root / "output.log").open("w") as output:
            process = subprocess.Popen(
                ["/bin/zsh", str(root / "scripts/check.sh")], cwd=root, env=env,
                stdout=output, stderr=subprocess.STDOUT, start_new_session=True,
            )
            try:
                if case in CANCELLATIONS:
                    deadline = time.monotonic() + 10
                    while not (root / "child.pid").exists() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    assert (root / "child.pid").exists(), "취소할 자식이 시작되지 않음"
                    if case == "int-group":
                        os.killpg(process.pid, signal.SIGINT)
                    else:
                        process.send_signal(signal.SIGTERM if case == "term" else signal.SIGINT)
                code = process.wait(timeout=10)
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
        content = (root / "output.log").read_text()
        errors = []
        if case in CANCELLATIONS:
            child = int((root / "child.pid").read_text())
            try:
                os.kill(child, 0)
                os.kill(child, signal.SIGKILL)
                errors.append("취소 후 자식이 남음")
            except ProcessLookupError:
                pass
        if code != expected:
            errors.append(f"종료코드 {code}, 기대값 {expected}")
        if "시작" not in content or "종료" not in content:
            errors.append("단계 시간 누락")
        runs = list((root / ".build/check-logs").glob("run.*"))
        if len(runs) != 1:
            errors.append("실행별 로그 폴더 누락")
        else:
            run = runs[0]
            if (run / "exit-code.txt").read_text().strip() != str(expected):
                errors.append("보존한 종료코드 불일치")
            if len((run / "timings.tsv").read_text().splitlines()) < 2:
                errors.append("단계별 시간 파일 누락")
            if case not in {"pipe-fail", "empty-output", "partial-output", "docs-fail", "prose-fail", "harness-fail"} and "합성 출력" not in (run / "debug-build.log").read_text():
                errors.append("원래 명령 출력 누락")
            if case in CANCELLATIONS and "취소 전 출력" not in (run / "debug-build.log").read_text():
                errors.append("취소 전 로그 유실")
            if case == "empty-output" and (run / "debug-build.log").read_bytes() != b"":
                errors.append("빈 원문 출력이 바뀜")
            if case == "partial-output":
                original = "stdout\nstderr\n개행 없는 마지막"
                if (run / "debug-build.log").read_text() != original or original not in content:
                    errors.append("stdout/stderr 순서나 개행 없는 마지막 출력 유실")
        if case in LEAKS:
            changed = (runs[0] / "user-folders.diff").read_text() if len(runs) == 1 else ""
            if Path(LEAKS[case]).name not in changed:
                errors.append("바뀐 사용자 파일 목록 누락")
            marker = "⚠" if case == "app-running-write" else "✘ 검사 중 DJCrate 사용자 폴더"
            if marker not in content:
                errors.append("사용자 폴더 변경 알림 누락")
        elif "사용자 폴더·로그 폴더가 바뀌었습니다" in content:
            errors.append("바뀌지 않은 사용자 폴더를 바뀌었다고 알림")
        # 문서·훅 검사가 실패하면 swift를 부르기 전에 끝난다.
        prefix_file = root / "defaults-prefix.txt"
        prefixes = prefix_file.read_text().splitlines() if prefix_file.exists() else []
        if case in {"docs-fail", "prose-fail", "harness-fail"}:
            prefixes = ["djc-test-AAAAAA-"]
        if not prefixes or len(set(prefixes)) != 1 or not re.fullmatch(r"djc-test-[A-Za-z0-9]{6}-", prefixes[0]):
            errors.append(f"시험 설정 접두사를 실행별로 주지 않음: {prefixes}")
        leaked = case in PREFERENCE_LEAKS and case != "preferences-other-run"
        if leaked:
            listed = (runs[0] / "preferences.diff").read_text() if len(runs) == 1 and (runs[0] / "preferences.diff").exists() else ""
            if "deck.leak.plist" not in listed or "✘ 검사 중 사용자 환경설정 폴더" not in content:
                errors.append("이번 실행이 남긴 시험 설정 파일을 알리지 않음")
        elif "사용자 환경설정 폴더" in content:
            errors.append("이번 실행 것이 아닌 시험 설정 파일을 실패로 셈")
        if case not in CANCELLATIONS and "모듈 경계 규칙: 위반 0개" not in content:
            errors.append("모듈 경계 규칙 검사를 먼저 돌리지 않음")
        if case == "missing-write-file" and "쓰기 그룹에 UsbWriter.swift가 없습니다" not in content:
            errors.append("옮긴 쓰기 입구 파일을 알리지 않음")
        if case in {"ok", "write-subfolder"} and not any("쓰기" in line and "(파일 66개," in line for line in content.splitlines()):
            errors.append("쓰기 그룹 파일 수 누락")
        expected_notes = {
            "missing-write-name": "쓰기 그룹에 RekordboxGridWriter 파일이 없습니다",
            "missing-write-gate": "쓰기 그룹에 RekordboxWriteGate+Live.swift가 없습니다",
            "missing-usb-write": "쓰기 그룹에 Usb/Write/ 파일이 없습니다",
            "few-write-files": "쓰기 그룹 파일이 64개로",
        }
        if case in expected_notes and expected_notes[case] not in content:
            errors.append("쓰기 그룹에서 빠진 파일을 알리지 않음: " + expected_notes[case])
        if case == "split-output" and ("☃" not in content or "▸ 진행:" not in content):
            errors.append("나뉜 UTF-8 출력이나 진행 알림 유실")
        if case == "live-library-write" and "실제 rekordbox 라이브러리 파일이 바뀌었습니다" not in content:
            errors.append("실제 rekordbox 파일 변경을 알리지 않음")
        if case == "stale-profile" and "커버리지 프로파일" not in content:
            errors.append("이번 시험이 만들지 않은 커버리지 프로파일을 읽음")
        # 앱이 켜져 있어 사용자 폴더 변경을 경고로만 넘긴 실행은 통과로 기록하지 않는다(P2-6).
        if case == "app-running-write" and (root / ".build/check-logs/last-pass").exists():
            errors.append("앱이 켜져 사용자 폴더 변경을 가릴 수 없는 실행을 통과로 기록함")
        # 끝 요약 블록: 모든 경우(취소 포함)에 단계·종료 코드·로그 폴더를 몇 줄로 낸다.
        summary = content.split("── 검사 요약", 1)[1] if "── 검사 요약" in content else ""
        if not summary:
            errors.append("끝 요약 블록 누락")
        elif len(runs) == 1 and str(runs[0]) not in summary and runs[0].name not in summary:
            errors.append("요약에 로그 폴더 누락")
        if case == "test-fail" and summary and ("✘" not in summary or "error: 합성 테스트 실패" not in summary
                                                or "실패한_시험" not in summary or "통과한_시험" in summary):
            errors.append("실패 요약에 실패한 시험·첫 오류 줄이 없음:\n" + summary)
        if case == "ok" and summary and ("✔ 통과" not in summary or len(summary.strip().splitlines()) > 15):
            errors.append("통과 요약이 짧지 않음:\n" + summary)
        if case not in VERBOSE_CASES and "✔ Test synthetic() passed" in content:
            errors.append("시험 통과 줄을 화면에 쏟음")
        if case == "ok" and "✔ Test run with 1 test passed" not in content:
            errors.append("시험 실행 요약 줄(CI가 grep함)을 화면에서 뺌")
        if case == "ansi-fail":
            if "\x1b" in summary or "error: missing import of 'DJCStorage'" not in summary or "MemberImportVisibility" not in summary:
                errors.append("요약의 오류 줄에 터미널 시퀀스가 남거나 오류 글이 빠짐:\n" + repr(summary))
            if len(runs) == 1 and "\x1b[1;31merror:" not in (runs[0] / "debug-build.log").read_text():
                errors.append("로그 원문의 색 코드를 지움")
        light = (root / "light-calls.txt").read_text().splitlines() if (root / "light-calls.txt").exists() else []
        expected_light = {"docs-fail": ["check-docs.py"], "prose-fail": ["check-docs.py", "check-prose.py"]}.get(
            case, ["check-docs.py", "check-prose.py", "test-harness.py --quiet"])
        if case not in CANCELLATIONS and light[:3] != expected_light:
            errors.append(f"전체 검사가 문서·훅 검사를 돌지 않음: {light}")
        if case in {"docs-fail", "prose-fail", "harness-fail"}:
            stage = {"docs-fail": "문서 검사", "prose-fail": "문장 규칙"}.get(case, "훅 검사")
            if (root / "calls.txt").exists():
                errors.append("문서·훅 검사가 실패했는데 빌드함")
            if f"✘ {stage}" not in summary:
                errors.append(f"요약에 실패한 {stage} 단계가 없음:\n" + summary)
            assert not errors, ", ".join(errors) + "\n" + content
            return
        if case == "ok":
            for stage in ("✔ 문서 검사", "✔ 문장 규칙", "✔ 훅 검사", "✔ 시험 지도 검사"):
                if stage not in summary:
                    errors.append(f"요약에 {stage} 단계가 없음:\n" + summary)
        calls = (root / "calls.txt").read_text().splitlines()
        if case == "debug-fail" and len(calls) != 1:
            errors.append("실패 뒤에도 다음 명령 실행")
        if case == "ok" and (
            calls.count("build --build-tests --enable-code-coverage") != 1
            or "test --skip-build --enable-code-coverage" not in calls
        ):
            errors.append("디버그·테스트 빌드 공유 누락")
        assert not errors, ", ".join(errors) + "\n" + content


def check_partition(arguments, case, expected, expected_calls):
    with tempfile.TemporaryDirectory(prefix="djc-check-partition-") as directory:
        root = Path(directory)
        prepare(root)
        env = dict(os.environ, PATH=str(root / "bin") + ":" + os.environ["PATH"], CASE=case, HOME=str(root / "home"),
                   LEAKS=json.dumps(LEAKS), PREFERENCE_LEAKS=json.dumps(PREFERENCE_LEAKS))
        env.pop("DJC_TEST_DEFAULTS_PREFIX", None)
        env.pop("DJC_CHECK_LOG_ROOT", None)
        env.pop("DJC_CIPHER_STRESS", None)
        env.pop("DJC_CHECK_TEST_KDF", None)
        if case.startswith("stress-env-"):
            env["DJC_CIPHER_STRESS"] = {"stress-env-invalid": "true", "stress-env-empty": "", "stress-env-zero": "0"}[case]
        result = subprocess.run(
            ["/bin/zsh", str(root / "scripts/check.sh"), *arguments], cwd=root, env=env,
            capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == expected, f"종료코드 {result.returncode}, 기대값 {expected}\n{result.stdout}"
        calls_file = root / "calls.txt"
        calls = calls_file.read_text().splitlines() if calls_file.exists() else []
        assert calls == expected_calls, f"검사 범위 불일치: {calls}"
        # 키 유도 장치 표지: 일상 검사(전체·--coverage)의 시험만 받는다. --quick·--stress는 실험·캡처가 장치를 끌 수 있어 주지 않는다.
        marker = (root / "kdf-env.txt").read_text().splitlines() if (root / "kdf-env.txt").exists() else []
        want_marker = "1" if arguments[:1] in ([], ["--coverage"]) else "unset"
        assert marker == [want_marker] * len(marker), f"{arguments} 키 유도 장치 표지 {marker}, 기대값 {want_marker}"
        light_file = root / "light-calls.txt"
        light = light_file.read_text().splitlines() if light_file.exists() else []
        if arguments == ["--coverage"]:
            assert light == ["check-docs.py", "check-prose.py", "test-harness.py --quiet"], f"--coverage(CI)가 문서·훅 검사를 돌지 않음: {light}"
        else:
            assert not light, f"{arguments}가 문서·훅 검사를 돎(CI의 coverage 묶음이 돈다): {light}"
        if expected_calls:
            run, = (root / ".build/check-logs").glob("run.*")
            assert (run / "exit-code.txt").read_text().strip() == str(expected), "종료코드 보존 누락"
            if arguments == ["--coverage"] and expected == 0:
                assert "목표 80%" in result.stdout and "목표 60%" in result.stdout, "커버리지 목표 검사 누락"
            if arguments and arguments[0] in {"--quick", "--stress"}:
                mode = arguments[0][2:]
                info = (run / "run-info.txt").read_text()
                test_filter = arguments[2] if mode == "quick" else "CipherColdOpenTests"
                for field in (f"mode={mode}", f"filter={test_filter}", "debug=coverage", "release=off",
                              "head=synthetic-head", "dirty=" + ("yes" if case == "dirty" else "no")):
                    assert field in info and field in result.stdout, f"검사 메타데이터 누락: {field}"
                assert not (run / "coverage.log").exists(), "부분 검사에서 커버리지 목표를 검사함"
                if expected == 0:
                    assert f"통과: {mode}" in result.stdout, "부분 성공의 모드 누락"
                    assert "목표 80%" not in result.stdout, "부분 검사를 전체 커버리지로 보고함"
                if mode == "stress":
                    values = (root / "stress-env.txt").read_text().splitlines()
                    assert values == ["1"] * len(expected_calls), f"stress 모드의 환경값 불일치: {values}"
                elif case == "stress-env-zero":
                    assert (root / "stress-env.txt").read_text().splitlines() == ["0", "0"], "일반 모드 환경값을 덮어씀"
            if case == "repeat":
                again = subprocess.run(
                    ["/bin/zsh", str(root / "scripts/check.sh"), *arguments], cwd=root, env=env,
                    capture_output=True, text=True, timeout=10,
                )
                assert again.returncode == 0, "반복 실행 실패"
                if arguments[0] == "--stress":
                    # stress는 확률 시험이라 같은 코드여도 늘 다시 돌린다.
                    assert calls_file.read_text().splitlines() == expected_calls * 2, "stress를 재사용함"
                    assert len(list((root / ".build/check-logs").glob("run.*"))) == 2, "반복 로그를 덮어씀"
                    prefixes = set((root / "defaults-prefix.txt").read_text().splitlines())
                    assert len(prefixes) == 2, f"시험 설정 접두사가 실행마다 다르지 않음: {prefixes}"
                else:
                    # 같은 작업 트리·모드·필터의 통과 기록이 있으면 돌리지 않고 그 로그 폴더를 알린다.
                    assert calls_file.read_text().splitlines() == expected_calls, "같은 작업 트리인데 다시 돌림"
                    assert f"재사용: {run.resolve()}" in again.stdout or f"재사용: {run}" in again.stdout, \
                        "재사용한 로그 폴더를 알리지 않음\n" + again.stdout
                    assert len(list((root / ".build/check-logs").glob("run.*"))) == 1, "재사용인데 로그 폴더를 만듦"


# 모듈 경계 규칙(scripts/check-imports.py): 합성 소스 트리·빚 목록 → (종료코드, 출력에 있어야 할 줄, 빌드까지 갔는지)
DEBT_LINE = "Sources/DJCApplication/Reader.swift\timport\tRekordboxKit\n"
# 뷰 규칙 경우의 합성 뷰 머리
VIEW_HEAD = "import SwiftUI\nstruct LibraryView: View {\n    var body: some View {\n        "
SLEEP_TEST = "Tests/DJCrateTests/SleepTests.swift"
SLEEP_ALLOW = "scripts/test-sleep-allow.txt"
SLEEP_POLL = "while !ready() { try await Task.sleep(for: .milliseconds(10)) }"
SLEEP_ALLOW_LINE = f"{SLEEP_TEST}\t상태 확인\t{SLEEP_POLL}\t1\n"
SLEEP_DEBT_LINE = f"{SLEEP_TEST}\ttest-sleep\tsleep 1곳\n"
IMPORT_CASES = {
    "imports-clean": ({"Sources/DJCApplication/Ok.swift": "import DJCDomain\nimport Foundation\n"}, "", 0, "위반 0개", True),
    "imports-new-violation": ({"Sources/DJCApplication/Reader.swift": "import RekordboxKit\n"}, "", 1,
                              "✘ 새 위반: Sources/DJCApplication/Reader.swift\timport\tRekordboxKit", False),
    "imports-in-debt": ({"Sources/DJCApplication/Reader.swift": "@testable import RekordboxKit\n"}, DEBT_LINE, 0, "빚 1개", True),
    "imports-paid-debt": ({"Sources/DJCApplication/Reader.swift": "import DJCDomain\n"}, DEBT_LINE, 1,
                          "✘ 갚은 빚(빚 목록에서 지워도 됨): Sources/DJCApplication/Reader.swift", False),
    "imports-infra-up": ({"Sources/RekordboxKit/Up.swift": "import DJCApplication\n"}, "", 1, "Up.swift\timport\tDJCApplication", False),
    "imports-core-api": ({"Sources/DJCDomain/Clock.swift": "let now = Date()\nlet id = UUID()\n"}, "", 1,
                         "Clock.swift\tapi\tDate()", False),
    "imports-api-in-comment": ({"Sources/DJCDomain/Clock.swift":
                                '// FileManager로 읽지 않는다. Date()\n/* UUID() /* 중첩 */ ProcessInfo */\nlet s = "Bundle.main \\(1) UserDefaults"\n'
                                'let t = #"Date()"#\nlet u = """\nUUID()\n"""\n'}, "", 0, "위반 0개", True),
    "imports-app-view": ({"Sources/DJCrate/Library/LibraryView.swift": "import DJCStorage\nimport SwiftUI\n"}, "", 1,
                         "LibraryView.swift\timport\tDJCStorage", False),
    "imports-app-assembly": ({"Sources/DJCrate/App/AppComposition.swift": "import DJCStorage\nimport DJCAdapters\n",
                              "Sources/DJCrate/Diagnostics/SelfTest.swift": "import RekordboxKit\n",
                              "Sources/djc/Lab/LabSQL.swift": "import RekordboxKit\n"}, "", 0, "위반 0개", True),
    "imports-cli-command": ({"Sources/djc/Commands/ReadCommands.swift": "import RekordboxKit\n"}, "", 1,
                            "ReadCommands.swift\timport\tRekordboxKit", False),
    "imports-unknown-module": ({"Sources/NewModule/New.swift": "import Foundation\n"}, "", 1, "규칙이 없는 모듈입니다: NewModule", False),
    "imports-test-defaults": ({"Tests/DJCrateTests/LeakTests.swift": 'let d = UserDefaults(suiteName: "x")!\n'}, "", 1,
                              "LeakTests.swift\ttest-defaults", False),
    "imports-test-sleep-fixed": ({SLEEP_TEST: "try await Task<Never, Never>.sleep(\nfor: .milliseconds(30))\n"
                                            "Thread.sleep(forTimeInterval: 0.03)\nDarwin.usleep(30_000)\n"
                                            "try await ContinuousClock().sleep(until: deadline)\n"},
                                 "", 1, "SleepTests.swift\ttest-sleep\tsleep 4곳", False),
    "imports-test-sleep-allowed": ({SLEEP_TEST: SLEEP_POLL + "\nawait waitForState(until: ready)\n"
                                               "await fakeClock.sleep(.seconds(2))\n"
                                               '// Task.sleep(for: .seconds(1))\nlet s = "Darwin.usleep(100)"\n',
                                   SLEEP_ALLOW: SLEEP_ALLOW_LINE}, "", 0, "위반 0개", True),
    "imports-test-sleep-added": ({SLEEP_TEST: SLEEP_POLL + "\n" + SLEEP_POLL + "\n",
                                 SLEEP_ALLOW: SLEEP_ALLOW_LINE}, "", 1, "SleepTests.swift\ttest-sleep\tsleep 1곳", False),
    "imports-test-sleep-poll-removed": ({
        SLEEP_TEST: "try await Task.sleep(for: .milliseconds(10))\n#expect(ready())\n",
        SLEEP_ALLOW: f"{SLEEP_TEST}\t상태 확인\twhile !ready() {{ >> try await Task.sleep(for: .milliseconds(10))\t1\n",
    }, "", 1, "SleepTests.swift\ttest-sleep\tsleep 1곳", False),
    "imports-test-sleep-poll-multiline": ({
        SLEEP_TEST: "while !ready() {\n    try await Task.sleep(for: .milliseconds(10))\n}\n",
        SLEEP_ALLOW: f"{SLEEP_TEST}\t상태 확인\twhile !ready() {{ >> try await Task.sleep(for: .milliseconds(10))\t1\n",
    }, "", 0, "위반 0개", True),
    "imports-test-sleep-allow-stale": ({SLEEP_TEST: "await waitForState(until: ready)\n", SLEEP_ALLOW: SLEEP_ALLOW_LINE},
                                       "", 1, "더는 쓰지 않는 시험 대기 허용 줄", False),
    "imports-test-sleep-debt-grew": ({SLEEP_TEST: "sleep(1)\nusleep(300)\n"}, SLEEP_DEBT_LINE, 1,
                                     "SleepTests.swift\ttest-sleep\tsleep(빚 1곳 → 지금 2곳)", False),
    "imports-test-sleep-debt-paid": ({SLEEP_TEST: "await waitForState(until: ready)\n"}, SLEEP_DEBT_LINE, 1,
                                     "✘ 갚은 빚(빚 목록에서 지워도 됨): " + SLEEP_DEBT_LINE.strip(), False),
    "imports-bad-debt-line": ({}, "파일만 있는 줄\n", 1, "빚 목록 줄 모양이 틀렸습니다", False),
    # 어느 타깃에도 속하지 않는 Swift 파일(재료 폴더를 옮기고 Package.swift만 고침)은 검사에서 빠지지 않고 실패한다.
    "imports-no-target": ({"Tests/Support/Moved/Fake.swift": "import RekordboxKit\n"}, "", 1,
                          "어느 타깃에도 속하지 않는 Swift 파일입니다: Tests/Support/Moved/Fake.swift", False),
    # 타깃 경로는 Package.swift에서 읽는다: 재료 타깃을 다른 폴더(시험 타깃 폴더 안 포함)로 옮겨도 그 타깃의 규칙으로 본다.
    "imports-package-path": ({"Tests/Support/Kit/Ports/Fake.swift": "import DJCApplication\nimport DJCTestKit\n"}, "", 0,
                             "위반 0개", True),
    "imports-unlisted-target": ({"Tests/DJCDomainTests/Kit/Helper.swift": "import Foundation\n"}, "", 1,
                                "규칙이 없는 모듈입니다: DomainKit", False),
    # 조립 지점 예외는 파일 이름으로만 준다: 이름이 비슷한 새 파일(접두 패턴이면 통과하던 것)은 화면 쪽 규칙을 따른다.
    "imports-assembly-prefix": ({"Sources/DJCrate/App/AppCompositionHelpers.swift": "import DJCStorage\n"}, "", 1,
                                "AppCompositionHelpers.swift\timport\tDJCStorage", False),
    # CLI 명령 표(CLI.swift)는 더 예외가 아니다(compat 본문은 명령 파일·유스케이스·조립 지점으로 옮겼다).
    "imports-cli-entry": ({"Sources/djc/CLI.swift": "import RekordboxKit\n"}, "", 1, "CLI.swift\timport\tRekordboxKit", False),
    # 목록에 적은 예외 파일이 없으면(지웠거나 옮김) 목록을 고치게 한다.
    "imports-stale-assembly": ({"Sources/djc/CLIComposition+Usb.swift": None}, "", 1,
                               "예외 목록의 파일이 없습니다: Sources/djc/CLIComposition+Usb.swift", False),
    # 외부 모듈(Sparkle)은 적은 파일에서만: 화면 모델·핵심부에서 import하면 위반이고, 적은 파일이 없어지면 목록을 고치게 한다.
    "imports-external-file": ({"Sources/DJCrate/App/AppUpdater.swift": "import Sparkle\nimport DJCApplication\n"}, "", 0, "위반 0개", True),
    "imports-external-outside": ({"Sources/DJCrate/Settings/UpdateSettingsModel.swift": "import Sparkle\n",
                                  "Sources/DJCApplication/Update.swift": "import Sparkle\n"}, "", 1,
                                 "UpdateSettingsModel.swift\timport\tSparkle", False),
    "imports-external-stale": ({"Sources/DJCrate/App/AppUpdater.swift": None}, "", 1,
                               "예외 목록의 파일이 없습니다: Sources/DJCrate/App/AppUpdater.swift", False),
    # DJLinkKit 패키지(Pro DJ Link, #268)는 DJCLink만 import한다. 그 DJCLink도 적은 타깃만 쓴다.
    "imports-link-only": ({"Sources/DJCLink/LinkDevice.swift": "import DJLinkKit\ninternal import DJLinkExportDBServer\n",
                           "Tests/DJCLinkTests/LinkDeviceTests.swift": "import DJCLink\nimport Testing\n"}, "", 0, "위반 0개", True),
    "imports-link-outside": ({"Sources/DJCAdapters/Link/LinkPorts+Live.swift": "import DJLinkKit\n",
                              "Sources/DJCrate/Link/LinkModel.swift": "import DJLinkControl\n",
                              "Sources/DJCLink/Passive.swift": "import DJLinkPassive\n",
                              "Tests/DJCLinkTests/LinkDeviceTests.swift": "import DJLinkKit\n"}, "", 1,
                             "LinkPorts+Live.swift\timport\tDJLinkKit", False),
    "imports-link-internal-targets": ({"Sources/DJCAdapters/Link/LinkPorts+Live.swift": "internal import DJLinkExportDBServer\n",
                                       "Sources/DJCLink/Unused.swift": "internal import DJLinkExportANLZ\n",
                                       "Sources/djc/CLIComposition.swift": "import CPcap\n",
                                       "Tests/DJCLinkTests/LinkDeviceTests.swift": "import DJLinkExportTestSupport\n"},
                                      "", 1, "LinkPorts+Live.swift\timport\tDJLinkExportDBServer", False),
    # 넓은 예외 폴더도 허용 import는 적은 것만: 목록 밖 모듈은 위반이고, 적었는데 아무도 쓰지 않으면 목록을 줄이게 한다.
    "imports-broad-folder": ({"Sources/djc/Lab/LabCipher.swift": "import SQLCipher\n"}, "", 1,
                             "LabCipher.swift\timport\tSQLCipher", False),
    "imports-broad-unused": ({"Sources/DJCrate/Diagnostics/Placeholder.swift": "import DJCAdapters\nimport DJCStorage\nimport RekordboxKit\n"}, "",
                             1, "예외가 쓰지 않는 모듈을 허용합니다: Sources/DJCrate/Diagnostics/ DJCAnalysis", False),
    # 핵심부 API: 환경 타입 Bundle은 이름 자체를, .main·.current·.now는 타입을 쓰지 않은 암묵 멤버도 잡는다(UIStrings의 Mutex<Bundle>(.main)).
    "imports-core-bundle": ({"Sources/DJCDomain/Strings.swift": "let storage = Mutex<Bundle>(.main)\nlet locale = Mutex<Locale>(.current)\n"}, "", 1,
                            "Strings.swift\tapi\tBundle", False),
    "imports-core-implicit": ({"Sources/DJCApplication/Clock.swift":
                               "func f(locale: Locale = .current) {}\nlet zone = TimeZone.current\nlet t: Date = .now\nlet q = g(queue: .main)\n"
                               "func h() -> Locale { return .current }\n"}, "", 1,
                              "Clock.swift\tapi\t.main·.current·.now(암묵 멤버)", False),
    "imports-core-implicit-names": ({"Sources/DJCApplication/Clock.swift": "let zone = TimeZone.current\n"}, "", 1,
                                    "Clock.swift\tapi\tLocale·TimeZone·Calendar.current", False),
    "imports-core-explicit-ok": ({"Sources/DJCApplication/Ok.swift":
                                  "let a = display.current\nlet b = value?.main\nlet c: Mode = .currentUsb\nlet d = DeckShortcuts.standard\n"
                                  "let e = rows\n    .current\nlet f = Locale(identifier: \"en_US_POSIX\")\n"}, "", 0, "위반 0개", True),
    # 핵심부에는 화면 상태가 없다: 관찰(Observation)은 앱 화면 모델에 둔다.
    "imports-core-observable": ({"Sources/DJCApplication/Session.swift": "import Observation\n@Observable final class Session {}\n"}, "", 1,
                                "Session.swift\tapi\tObservation", False),
    # 핵심부는 동기 일을 Task.detached로 협력 풀에 올리지 않는다(막는 입출력은 BlockingWork.run, 취소를 보는 계산은 @concurrent).
    "imports-core-detached": ({"Sources/DJCApplication/Reader.swift":
                               "let v = try await Task.detached(priority: .utility) { try read() }.value\n"
                               "// Task.detached 대신 BlockingWork.run\nlet w = await BlockingWork.run { read() }\n"}, "", 1,
                              "Reader.swift\tapi\tTask.detached", False),
    # 뷰 규칙(MVVM): View를 채택한 타입이 든 앱 파일은 Task를 시작하지 않고 await하지 않는다(화면 모델 메서드를 부른다).
    "imports-view-task": ({"Sources/DJCrate/Library/LibraryView.swift":
                           """%sButton("저장") { Task { await model.save() } }\n    }\n}\n""" % VIEW_HEAD}, "", 1,
                          "LibraryView.swift\tview-task\tTask 1곳", False),
    "imports-view-task-detached": ({"Sources/DJCrate/Library/LibraryView.swift":
                                    VIEW_HEAD + 'Text("a").onAppear { Task.detached(priority: .low) { load() } }\n    }\n}\n'}, "", 1,
                                   "LibraryView.swift\tview-task\tTask 1곳", False),
    # 허용: 수명 수식어 .task에서 화면 모델 메서드 하나를 await만 하는 것(SwiftUI가 수명을 맡고, 뷰에는 로직이 없다).
    "imports-view-task-modifier": ({"Sources/DJCrate/Library/LibraryView.swift":
                                    VIEW_HEAD + 'Text("a").task { await model.load(store: store) }\n'
                                    '            .task(id: Request(source: source?.track, revision: revision)) {\n'
                                    '                await model.load(source: source?.track, rows: rows)\n            }\n    }\n'
                                    '    @State private var job: Task<Void, Never>?\n}\n'}, "", 0, "위반 0개", True),
    # 수식어 안이라도 로직·호출 둘 이상·받는 쪽 없는 호출(뷰 자신의 메서드)은 센다.
    "imports-view-task-modifier-logic": ({"Sources/DJCrate/Library/LibraryView.swift":
                                          VIEW_HEAD + 'Text("a").task { if await model.load() { dismiss() } }\n'
                                          '            .task { await load() }\n            .task { await app.runner().loop() }\n    }\n}\n'},
                                         "", 1, "LibraryView.swift\tview-task\tawait 3곳", False),
    # 뷰가 아닌 앱 파일(화면 모델)·AppKit 다리(NSViewRepresentable)는 보지 않는다.
    "imports-view-task-not-view": ({"Sources/DJCrate/Library/LibraryModel.swift":
                                    "final class LibraryModel {\n    func save() { Task { await store.save() } }\n}\n",
                                    "Sources/DJCrate/Library/TableBridge.swift":
                                    "struct TableBridge: NSViewRepresentable {\n    func update() { Task { await x.y() } }\n}\n"}, "", 0, "위반 0개", True),
    # 지금 있는 것은 빚 목록에 곳 수로 고정한다. 같으면 통과, 늘면 새 위반, 줄면 빚 목록을 고치게 한다.
    "imports-view-task-in-debt": ({"Sources/DJCrate/Library/LibraryView.swift":
                                   VIEW_HEAD + 'Button("a") { Task { save() } }\n        Button("b") { Task { save() } }\n    }\n}\n'},
                                  "Sources/DJCrate/Library/LibraryView.swift\tview-task\tTask 2곳\n", 0, "빚 1개", True),
    "imports-view-task-more": ({"Sources/DJCrate/Library/LibraryView.swift":
                                VIEW_HEAD + 'Button("a") { Task { save() } }\n        Button("b") { Task { save() } }\n    }\n}\n'},
                               "Sources/DJCrate/Library/LibraryView.swift\tview-task\tTask 1곳\n", 1,
                               "✘ 새 위반: Sources/DJCrate/Library/LibraryView.swift\tview-task\tTask(빚 1곳 → 지금 2곳)", False),
    "imports-view-task-fewer": ({"Sources/DJCrate/Library/LibraryView.swift":
                                 VIEW_HEAD + 'Button("a") { Task { save() } }\n    }\n}\n'},
                                "Sources/DJCrate/Library/LibraryView.swift\tview-task\tTask 2곳\n", 1,
                                "✘ 갚은 빚(빚 목록 고치기): Sources/DJCrate/Library/LibraryView.swift\tview-task\tTask(빚 2곳 → 지금 1곳)", False),
    # 쓰기 입구 호출처(SAFE-4·USB-7, #380): Sources/ 안에서 목록 밖 파일이 입구를 부르면 실패하고, 안내는 규칙 ID와 포트를 적는다.
    # rekordbox 입구는 Lab/ 폴더도 부르지만 USB 입구(UsbWriter)는 UsbImageLab.swift의 write만이라 다른 Lab/ 파일은 실패한다.
    "imports-write-entry-lab-usb": ({"Sources/djc/Lab/OtherLab.swift": "import Foundation\nlet r = try UsbWriter.write(changes, root: root)\n"}, "", 1,
                                    "Sources/djc/Lab/OtherLab.swift:2: USB-7: ", False),
    "imports-write-entry-usb-method": ({"Sources/djc/Lab/UsbImageLab.swift":
                                        "import Foundation\nlet r = try UsbWriter.write(changes)\ntry UsbWriter.recover(root: root)\n"}, "", 1,
                                       "Sources/djc/Lab/UsbImageLab.swift:3: USB-7: ", False),
    # 문자열 보간 안의 호출도 호출이고, 별칭·.self로 넘기면 허용 메서드를 건너뛸 수 있어 함께 막는다.
    "imports-write-entry-interpolation": ({"Sources/djc/Lab/OtherLab.swift":
                                           'import Foundation\nprint("결과: \\(try UsbWriter.recover(root: root).outcome)")\n'}, "", 1,
                                          "Sources/djc/Lab/OtherLab.swift:2: USB-7: ", False),
    "imports-write-entry-alias": ({"Sources/djc/Lab/UsbImageLab.swift":
                                   "import Foundation\ntypealias W = UsbWriter\nlet r = try UsbWriter.write(changes)\nlet m = UsbWriter.self\n"}, "", 1,
                                  "Sources/djc/Lab/UsbImageLab.swift:2: USB-7: ", False),
    "imports-write-entry-alias-module": ({"Sources/djc/Lab/UsbImageLab.swift":
                                          "import Foundation\nlet r = try UsbWriter.write(changes)\ntypealias W = RekordboxKit.UsbWriter\n"}, "", 1,
                                         "Sources/djc/Lab/UsbImageLab.swift:3: USB-7: ", False),
    # 중첩 타입을 가르는 확인은 같은 줄만 본다: 다음 줄이 문자열로 시작해 .write가 이어져도 별칭을 놓치지 않는다
    "imports-write-entry-alias-next-line": ({"Sources/djc/Lab/UsbImageLab.swift":
                                             'import Foundation\nlet r = try UsbWriter.write(changes)\ntypealias W = UsbWriter\n"복구 시작".write(to: &log)\n'
                                             'let x = try W.recover(root: root)\n'}, "", 1,
                                            "Sources/djc/Lab/UsbImageLab.swift:3: USB-7: ", False),
    # 보간 안의 블록 주석이 괄호 깊이를 흐리지 않는다: 닫는 괄호 뒤의 호출도 잡는다
    "imports-write-entry-interpolation-comment": ({"Sources/djc/Lab/OtherLab.swift":
                                                   'import Foundation\nprint("\\(String(/* 기준 */ 0) + String(describing: try UsbWriter.recover(root: root).outcome))")\n'},
                                                  "", 1, "Sources/djc/Lab/OtherLab.swift:2: USB-7: ", False),
    "imports-write-entry-app": ({"Sources/DJCrate/Library/LibraryModel.swift":
                                 "final class LibraryModel {\n    func save() throws { try RekordboxWriter.write(drafts: []) }\n}\n"}, "", 1,
                                "Sources/DJCrate/Library/LibraryModel.swift:2: SAFE-4: ", False),
    # 입구 이름이 둘레 글자와 이어진 것(writesHistories), 주석·문자열, 입구 자신(RekordboxKit), 시험 파일, 허용한 Lab/ 파일은 보지 않거나 허용한다.
    "imports-write-entry-ok": ({"Sources/DJCrate/Library/HistoryStore.swift":
                                '// RekordboxWriter.write는 반영 세션만\nlet s = "RekordboxTrackWriter.delete"\nlet h = RekordboxWriter.writesHistories\n'
                                'let t = "\\(count)곡 RekordboxWriter.write 안내 \\(name.count)"\n'
                                'typealias Status = UsbWriter.JournalStatus\n',
                                "Sources/RekordboxKit/Inner.swift": "func f() { try RekordboxWriter.write(drafts: []) }\n",
                                "Tests/DJCrateTests/WriteTests.swift": "func t() { try RekordboxWriter.restore(backup) }\nlet u = UsbWriter.write\n",
                                "Sources/djc/Lab/CueLab.swift": "func g() { try RekordboxWriter.write(drafts: [])\n try RekordboxTrackWriter.add([]) }\n"},
                               "", 0, "위반 0개", True),
    # 고정 파일이 없어지거나 더는 입구를 부르지 않으면 목록을 지금 모양으로 고치게 한다.
    "imports-write-entry-stale-rekordbox": ({"Sources/DJCrate/Diagnostics/TrackSelfTest.swift": "import Foundation\n"}, "", 1,
                                            "쓰기 입구를 더는 부르지 않는 고정 파일입니다: Sources/DJCrate/Diagnostics/TrackSelfTest.swift", False),
    "imports-write-entry-stale-usb": ({"Sources/djc/Lab/UsbImageLab.swift": "import Foundation\nlet r = RekordboxWriter.write(drafts: [])\n"}, "", 1,
                                      "쓰기 입구를 더는 부르지 않는 고정 파일입니다: Sources/djc/Lab/UsbImageLab.swift", False),
    "imports-write-entry-missing": ({"Sources/DJCAdapters/Usb/UsbLibraryEngine+Writer.swift": None}, "", 1,
                                    "예외 목록의 파일이 없습니다: Sources/DJCAdapters/Usb/UsbLibraryEngine+Writer.swift", False),
    # --summary는 빚 표와 함께 예외 목록을 보이고 폴더 예외가 넓다는 사실을 따로 적는다.
    "imports-summary": ({}, "", 0, "위반 0개", True),
}
# 경우마다 합성 패키지에 더하거나 바꿀 타깃(이름, 종류, 경로)
IMPORT_TARGETS = {
    "imports-unknown-module": [("NewModule", "regular", None)],
    "imports-package-path": [("PortTestKit", "regular", "Tests/Support/Kit/Ports")],
    "imports-unlisted-target": [("DomainKit", "regular", "Tests/DJCDomainTests/Kit")],
}


def check_imports(case, files, debt, expected, note, built):
    with tempfile.TemporaryDirectory(prefix="djc-check-imports-") as directory:
        root = Path(directory)
        prepare(root)
        for relative, content in files.items():
            if content is None:
                (root / relative).unlink()
                continue
            (root / relative).parent.mkdir(parents=True, exist_ok=True)
            (root / relative).write_text(content)
        (root / "scripts/import-debt.txt").write_text("# 합성 빚 목록\n" + debt)
        if case in IMPORT_TARGETS:
            changed = {name: (name, kind, path) for name, kind, path in IMPORT_TARGETS[case]}
            targets = [changed.pop(name, (name, kind, path)) for name, kind, path in PREPARE_TARGETS] + list(changed.values())
            (root / "dump.json").write_text(package_dump(targets))
        env = dict(os.environ, PATH=str(root / "bin") + ":" + os.environ["PATH"], CASE="ok", HOME=str(root / "home"),
                   LEAKS=json.dumps(LEAKS), PREFERENCE_LEAKS=json.dumps(PREFERENCE_LEAKS))
        for name in ("DJC_TEST_DEFAULTS_PREFIX", "DJC_CHECK_LOG_ROOT", "DJC_CIPHER_STRESS"):
            env.pop(name, None)
        result = subprocess.run(
            ["/bin/zsh", str(root / "scripts/check.sh"), "--quick", "--filter", "SampleTests"], cwd=root, env=env,
            capture_output=True, text=True, timeout=20,
        )
        assert result.returncode == expected, f"종료코드 {result.returncode}, 기대값 {expected}\n{result.stdout}{result.stderr}"
        assert note in result.stdout, f"출력에 {note!r} 없음\n{result.stdout}"
        assert (root / "calls.txt").exists() == built, "모듈 경계 위반에도 빌드함" if not built else "통과했는데 빌드하지 않음"
        if case == "imports-link-outside":
            # 어댑터·앱·시험 타깃의 DJLinkKit 제품 import와 DJCLink의 적지 않은 제품 import를 모두 잡는다.
            for line in ("LinkModel.swift\timport\tDJLinkControl", "Sources/DJCLink/Passive.swift\timport\tDJLinkPassive",
                         "Tests/DJCLinkTests/LinkDeviceTests.swift\timport\tDJLinkKit"):
                assert line in result.stdout, f"출력에 {line!r} 없음\n{result.stdout}"
        if case == "imports-link-internal-targets":
            for line in ("Unused.swift\timport\tDJLinkExportANLZ", "CLIComposition.swift\timport\tCPcap",
                         "LinkDeviceTests.swift\timport\tDJLinkExportTestSupport"):
                assert line in result.stdout, f"출력에 {line!r} 없음\n{result.stdout}"
        if case == "imports-summary":
            summary = subprocess.run([sys.executable, str(root / "scripts/check-imports.py"), "--summary"], cwd=root, env=env,
                                     capture_output=True, text=True, timeout=20)
            assert summary.returncode == 0, summary.stdout + summary.stderr
            for line in ("| Sources/DJCrate/App/AppComposition.swift | 조립 지점(파일) |",
                         "| Sources/djc/Lab/ | 넓은 예외(폴더) |", "| Sources/DJCrate/Diagnostics/ | 넓은 예외(폴더) |",
                         "넓은 예외(폴더 단위, 허용 import 목록은 위 표):"):
                assert line in summary.stdout, f"요약에 {line!r} 없음\n{summary.stdout}"
        if case == "imports-new-violation":
            # 빚 목록 다시 쓰기(--write-debt) 뒤에는 같은 위반이 빚으로 통과한다.
            subprocess.run([sys.executable, str(root / "scripts/check-imports.py"), "--write-debt"], check=True,
                           capture_output=True, timeout=20)
            assert DEBT_LINE in (root / "scripts/import-debt.txt").read_text(), "빚 목록에 위반을 적지 않음"
            again = subprocess.run([sys.executable, str(root / "scripts/check-imports.py")], capture_output=True, text=True, timeout=20)
            assert again.returncode == 0, "다시 쓴 빚 목록으로 통과하지 않음\n" + again.stdout


# 바꾼 파일 → 시험 고르기(scripts/affected-tests.py). 실제 모듈 이름을 쓴 작은 합성 패키지로 본다
# (모듈 경계 검사가 모르는 모듈 이름을 거부하므로). 시험 타깃 4개, Suite 9개.
SYNTHETIC_TARGETS = [
    ("DJCDomain", "regular", None, []),
    ("DJCApplication", "regular", None, ["DJCDomain"]),
    ("RekordboxKit", "regular", None, ["DJCDomain", "SQLCipher"]),
    ("djc", "regular", None, ["DJCApplication"]),
    ("DJCrate", "regular", None, ["DJCApplication"]),
    # 쓰기 입구 호출처의 고정 파일(prepare)이 이 타깃 안에 있다
    ("DJCAdapters", "regular", None, ["DJCApplication"]),
    ("djcExecutable", "executable", None, ["djc"]),
    ("DJCTestKit", "regular", "Tests/Support/Kit", ["DJCDomain"]),
    ("DJCDomainTests", "test", None, ["DJCDomain", "DJCTestKit"]),
    ("DJCApplicationTests", "test", None, ["DJCApplication", "DJCDomain"]),
    ("RekordboxKitTests", "test", None, ["RekordboxKit", "DJCDomain"]),
    ("djcTests", "test", None, ["djc"]),
]
SYNTHETIC_FILES = {
    "Package.swift": "// 합성 패키지\n",
    ".gitignore": "fakebin/\nswift-calls.txt\ndump.json\n.build/\n",
    "Sources/DJCDomain/Foo.swift": "public struct Foo {\n    public init() {}\n}\n",
    "Sources/DJCDomain/Foo+Format.swift": "extension Foo {\n    var text: String { \"\" }\n}\n",
    "Sources/DJCDomain/Bar.swift": "public enum Bar {}\n",
    "Sources/DJCApplication/AppThing.swift": "import DJCDomain\npublic struct AppThing {}\n",
    "Sources/DJCApplication/Lonely.swift": "struct Lonely {}\n",
    "Sources/DJCApplication/Prompt.swift": "struct Prompt {\n    let title = String(ui: \"안녕\")\n}\n",
    "Sources/RekordboxKit/RekordboxWriter.swift": "public enum RekordboxWriter {}\n",
    "Sources/djc/Command.swift": "struct Command {}\n",
    "Sources/djcExecutable/main.swift": "print(1)\n",
    "Sources/DJCrate/Resources/Localizable.xcstrings": "{}\n",
    "Tests/Support/Kit/Helper.swift": "public struct KitHelper {}\n",
    "Tests/DJCDomainTests/FooTests.swift": "import Testing\nstruct FooTests {\n    @Test func a() { _ = Foo() }\n}\n",
    "Tests/DJCDomainTests/DomainMiscTests.swift": "import Testing\nstruct DomainMiscTests {\n    @Test func a() {}\n}\n",
    "Tests/DJCDomainTests/Domain2Tests.swift": "import Testing\nstruct Domain2Tests {\n    @Test func a() { _ = DomainFixture() }\n}\n",
    "Tests/DJCDomainTests/Domain3Tests.swift": "import Testing\n@Suite(\"셋\") struct Domain3Tests {\n    @Test func a() {}\n}\n",
    "Tests/DJCDomainTests/Helpers.swift": "struct DomainFixture {}\n",
    "Tests/DJCApplicationTests/AppThingTests.swift": "import Testing\nstruct AppThingTests {\n    @Test func a() { _ = (AppThing(), Foo()) }\n}\n",
    "Tests/RekordboxKitTests/WriterTests.swift": "import Testing\nstruct WriterTests {\n    @Test func a() { _ = RekordboxWriter.self }\n}\n",
    "Tests/RekordboxKitTests/WriteGuardTests.swift": "import Testing\nstruct WriteGuardTests {\n    @Test func a() {}\n}\n",
    "Tests/RekordboxKitTests/KitMiscTests.swift": "import Testing\nstruct KitMiscTests {\n    @Test func a() {}\n}\n",
    "Tests/djcTests/CommandTests.swift": "import Testing\nstruct CommandTests {\n    @Test func a() { _ = Command() }\n}\n",
}
SYNTHETIC_MAP = """# 합성 시험 지도
group rekordbox-safety
when Sources/RekordboxKit/RekordboxWriter*.swift
suite RekordboxKitTests.WriteGuardTests
note 쓰기 관문을 바꿨으면 안전 시험이 함께 돕니다
require 합성 필수 검사를 돌리세요
maybe Sources/RekordboxKit/Write/RekordboxWriter*.swift

group write-coverage
when Sources/RekordboxKit/RekordboxWriter*.swift
check write-coverage
target RekordboxKitTests

group djc-process
when Sources/djcExecutable/**
target djcTests

group localization
when Sources/**/*.xcstrings
suite DJCDomainTests.DomainMiscTests

group no-tests
when .gitignore
none

needs djcTests djc
"""


def synthetic_dump():
    targets = []
    for name, kind, path, dependencies in SYNTHETIC_TARGETS:
        target = {"name": name, "type": kind, "dependencies": [
            SQLCIPHER_PRODUCT if d == "SQLCipher" else {"byName": [d, None]} for d in dependencies
        ]}
        if path:
            target["path"] = path
        targets.append(target)
    return json.dumps({"name": "DJCrate", "targets": targets})


def make_synthetic_repo(root, test_map=SYNTHETIC_MAP, optin=None, gated=None):
    """합성 패키지와 package dump-package만 아는 가짜 swift(부를 때마다 swift-calls.txt에 남김).
    optin이 있으면 선택 실행 목록(scripts/optin-suites.txt)을, gated가 있으면 그 시험 파일들(경로 → 내용)을 더한다."""
    for relative, content in {**SYNTHETIC_FILES, **(gated or {})}.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(content)
    (root / "scripts").mkdir(exist_ok=True)
    shutil.copy(AFFECTED, root / "scripts/affected-tests.py")
    (root / "scripts/test-map.txt").write_text(test_map)
    if optin is not None:
        (root / "scripts/optin-suites.txt").write_text(optin)
    (root / "dump.json").write_text(synthetic_dump())
    fake = root / "fakebin"
    fake.mkdir(exist_ok=True)
    (fake / "swift").write_text(f"#!{sys.executable}\n" + r'''
import pathlib, sys
root = pathlib.Path.cwd()
with open(root / "swift-calls.txt", "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\n")
if sys.argv[1:3] == ["package", "dump-package"]:
    print((root / "dump.json").read_text())
    sys.exit(0)
sys.exit(9)
''')
    (fake / "swift").chmod(0o755)


def run_affected(root, *arguments, extra_env=None):
    env = dict(os.environ, PATH=str(root / "fakebin") + ":" + os.environ["PATH"])
    for name, value in (extra_env or {}).items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    return subprocess.run([sys.executable, str(root / "scripts/affected-tests.py"), *arguments], cwd=root, env=env,
                          capture_output=True, text=True, timeout=30)


def affected_json(root, *files):
    result = run_affected(root, "--files", *files, "--json")
    assert result.returncode == 0, f"종료코드 {result.returncode}\n{result.stdout}{result.stderr}"
    return json.loads(result.stdout)


# 바꾼 파일 → (범위, 고른 Suite, 통째로 고른 타깃, 빌드할 타깃, 켤 검사, 이유에 있어야 할 말)
AFFECTED_CASES = {
    "affected-test-file": (["Tests/DJCDomainTests/FooTests.swift"], "tests",
                           ["DJCDomainTests.FooTests"], [], ["DJCDomainTests"], ["imports"], "시험 파일"),
    "affected-source-direct-and-symbol": (["Sources/DJCDomain/Foo.swift"], "tests",
                                          ["DJCApplicationTests.AppThingTests", "DJCDomainTests.FooTests"], [],
                                          ["DJCApplicationTests", "DJCDomainTests"], ["imports"], "Foo"),
    "affected-extension-file": (["Sources/DJCDomain/Foo+Format.swift"], "tests",
                                ["DJCApplicationTests.AppThingTests", "DJCDomainTests.FooTests"], [],
                                ["DJCApplicationTests", "DJCDomainTests"], ["imports"], "Foo"),
    "affected-safety-map": (["Sources/RekordboxKit/RekordboxWriter.swift"], "tests",
                            ["RekordboxKitTests.WriteGuardTests", "RekordboxKitTests.WriterTests"], ["RekordboxKitTests"],
                            ["RekordboxKitTests"], ["imports", "write-coverage"], "rekordbox-safety"),
    "affected-untested-source": (["Sources/DJCApplication/Lonely.swift"], "tests",
                                 [], ["DJCApplicationTests", "djcTests"], ["DJCApplicationTests", "djcTests"], ["imports"],
                                 "시험이 닿지 않는 소스"),
    "affected-test-helper": (["Tests/DJCDomainTests/Helpers.swift"], "tests",
                             [], ["DJCDomainTests"], ["DJCDomainTests"], ["imports"], "시험 도우미"),
    "affected-test-kit": (["Tests/Support/Kit/Helper.swift"], "tests",
                          [], ["DJCDomainTests"], ["DJCDomainTests"], ["imports"], "DJCTestKit"),
    "affected-executable-map": (["Sources/djcExecutable/main.swift"], "tests",
                                [], ["djcTests"], ["djcTests"], ["imports"], "djc-process"),
    "affected-package-widens": (["Package.swift"], "full", [], [], [], [], "Package.swift"),
    "affected-check-script-widens": (["scripts/check.sh"], "full", [], [], [], [], "scripts/check.sh"),
    "affected-github-widens": ([".github/workflows/check.yml"], "full", [], [], [], [], ".github"),
    "affected-half-widens": (["Sources/DJCDomain/Bar.swift"], "full", [], [], [], [], "절반"),
    "affected-unknown-widens": (["weird/thing.bin"], "full", [], [], [], [], "weird/thing.bin"),
    "affected-docs-only": (["docs/ci.md", "AGENTS.md", ".claude/rules/x.md"], "none", [], [], [], [], "문서"),
    "affected-docs-with-checker": (["docs/ci.md"], "none", [], [], [], ["docs"], "check-docs.py"),
    "affected-harness": (["scripts/hooks/guard.sh", ".claude/settings.json"], "none", [], [], [], ["harness"], "test-harness.py"),
    # 하네스 자신(훅·검사 스크립트·.claude)만 바꾸면 넓히지 않고 두 검사만 돈다
    "affected-harness-self": (["scripts/test-harness.py", "scripts/check-docs.py", "scripts/hooks/stop.py",
                               "scripts/check-prose.py", "scripts/prose-baseline.txt", "scripts/prose-terms.txt",
                               "scripts/worker-lock.sh", ".claude/rules/x.md", ".claude/settings.json", ".claude/skills/v/SKILL.md"], "none",
                              [], [], [], ["docs", "harness"], "test-harness.py"),
    "affected-map-none": ([".gitignore"], "none", [], [], [], [], "no-tests"),
    "affected-translations": (["Sources/DJCrate/Resources/Localizable.xcstrings"], "tests",
                              ["DJCDomainTests.DomainMiscTests"], [], ["DJCDomainTests"], ["translations"], "localization"),
    "affected-ui-string": (["Sources/DJCApplication/Prompt.swift"], "tests",
                           [], ["DJCApplicationTests", "djcTests"], ["DJCApplicationTests", "djcTests"], ["imports", "translations"],
                           "화면 문구"),
    "affected-script-tests": (["scripts/affected-tests.py", "scripts/test-map.txt"], "none", [], [], [], ["scripts"],
                              "test-check.py"),
    # test-check.py가 시험하는 스크립트(모듈 경계 검사·CI 비교 기준)도 그 회귀를 돈다. CI에 늘 돌던 따로 단계가 없어졌다.
    "affected-imports-script": (["scripts/check-imports.py"], "none", [], [], [], ["imports", "scripts"], "test-check.py"),
    "affected-ci-base": (["scripts/ci-base.sh"], "none", [], [], [], ["scripts"], "test-check.py"),
    "affected-ci-mtimes": (["scripts/ci-mtimes.py"], "none", [], [], [], ["scripts"], "test-check.py"),
    # Swift를 바꾸면 실제 지도로 안전 시험 고르기를 확인한다(test-check.py의 affected-real-map·safety-, 몇 초).
    # 파일을 옮기면 지도 when이 다른 파일에 맞아도 안전 Suite를 못 고를 수 있다. 전체 test-check가 늘 돌던 CI 단계를 대신한다.
    "affected-selection": (["Tests/DJCDomainTests/FooTests.swift"], "tests",
                           ["DJCDomainTests.FooTests"], [], ["DJCDomainTests"], ["imports", "selection"], "안전 시험 선택"),
    # 시험 지도·선택 실행 목록만 바뀌면 검사 스크립트 회귀 전체 대신 실제 지도·목록 경우만 돈다(#420). 다른 검사 스크립트가
    # 함께 바뀌면 그 회귀 전체가 돈다.
    "affected-map-only": (["scripts/test-map.txt"], "none", [], [], [], ["selection"], "optin-real"),
    "affected-optin-only": (["scripts/optin-suites.txt"], "none", [], [], [], ["selection"], "optin-real"),
    "affected-map-and-optin": (["scripts/test-map.txt", "scripts/optin-suites.txt"], "none", [], [], [], ["selection"], "optin-real"),
    "affected-map-and-swift": (["scripts/test-map.txt", "Tests/DJCDomainTests/FooTests.swift"], "tests",
                               ["DJCDomainTests.FooTests"], [], ["DJCDomainTests"], ["imports", "selection"], "optin-real"),
    "affected-map-github": ([".github/pull_request_template.md", "scripts/test-map.txt"], "full", [], [], [], [], ".github"),
    "affected-map-with-script": (["scripts/test-map.txt", "scripts/optin-suites.txt", "scripts/ci-base.sh"], "none",
                                 [], [], [], ["scripts"], "test-check.py"),
    "affected-imports-only": (["scripts/import-debt.txt"], "none", [], [], [], ["imports"], "모듈 경계"),
    "affected-deleted-test": (["Tests/DJCDomainTests/GoneTests.swift"], "build", [], [], [], ["imports"], "지운"),
}


MAP_SELECTION_CASES = {"affected-map-only", "affected-optin-only", "affected-map-and-optin", "affected-map-and-swift"}


def check_affected(case, files, scope, suites, whole, targets, checks, reason):
    with tempfile.TemporaryDirectory(prefix="djc-affected-") as directory:
        root = Path(directory)
        make_synthetic_repo(root)
        if case == "affected-docs-with-checker":
            (root / "scripts/check-docs.py").write_text("print('문서 검사')\n")
        if case in ("affected-selection", "affected-optin-only") or case.startswith("affected-map-"):
            (root / "scripts/test-check.py").write_text("print('검사 스크립트 회귀')\n")
        if case in ("affected-harness", "affected-harness-self"):
            (root / "scripts/test-harness.py").write_text("print('훅 검사')\n")
        if case == "affected-harness-self":
            (root / "scripts/check-docs.py").write_text("print('문서 검사')\n")
        plan = affected_json(root, *files)
        assert plan["files"] == sorted(files), f"바꾼 파일 목록 불일치: {plan['files']}"
        assert plan["scope"] == scope, f"범위 {plan['scope']}, 기대값 {scope}\n{json.dumps(plan, ensure_ascii=False, indent=1)}"
        if scope == "tests":
            assert sorted(plan["suites"]) == sorted(suites), f"고른 Suite 불일치: {plan['suites']}"
            assert sorted(plan["wholeTargets"]) == sorted(whole), f"통째로 고른 타깃 불일치: {plan['wholeTargets']}"
            assert sorted(plan["targets"]) == sorted(targets), f"빌드할 타깃 불일치: {plan['targets']}"
            # 고른 Suite는 타깃 이름으로 앵커한 정규식 하나로 모은다(앵커가 없으면 다른 타깃의 같은 이름도 맞는다).
            pattern = re.compile(plan["filter"])
            assert plan["filter"].startswith("^"), f"필터가 앵커되지 않음: {plan['filter']}"
            for suite in suites:
                assert pattern.search(suite + "/a()"), f"필터가 {suite}를 고르지 않음: {plan['filter']}"
            for target in whole:
                assert pattern.search(target + ".AnySuite/a()"), f"필터가 {target} 전체를 고르지 않음: {plan['filter']}"
            assert not pattern.search("DJCDomainTests.KitMiscTests/a()") or "DJCDomainTests" in whole, "다른 Suite까지 고름"
            assert not pattern.search("OtherTests.FooTests/a()"), "다른 타깃의 같은 이름 Suite까지 고름"
            if "djcTests" in targets:
                assert plan["products"] == ["djc"], f"djc 프로세스 시험인데 djc 제품을 빌드하지 않음: {plan['products']}"
            else:
                assert plan["products"] == [], f"필요 없는 제품 빌드: {plan['products']}"
        else:
            assert plan["filter"] is None and plan["targets"] == [], "시험을 고르지 않는 범위에 필터가 있음"
        if scope == "full":
            assert plan["widen"] and reason in plan["widen"], f"넓힌 이유 누락: {plan['widen']}"
        else:
            assert plan["widen"] is None, f"넓히지 않아야 함: {plan['widen']}"
            text = json.dumps(plan["reasons"], ensure_ascii=False) + " ".join(plan["notes"])
            assert reason in text, f"이유에 {reason!r} 없음: {text}"
        enabled = sorted(name for name, on in plan["checks"].items() if on)
        assert scope == "full" or enabled == sorted(checks), f"켠 검사 불일치: {enabled}"
        # check.sh가 안전 시험 선택 검사에 넘길 test-check.py 인자. 지도·목록이 바뀌면 실제 목록 경우(optin-real)도 붙인다.
        if scope != "full":
            want = (["affected-real-map", "safety-"] + (["optin-real"] if case in MAP_SELECTION_CASES else [])
                    if "selection" in checks else [])
            assert plan["selection"] == want, f"선택 검사 인자 {plan['selection']}, 기대값 {want}"
        # check.sh를 바꾸면 전체로 넓히면서 검사 스크립트 회귀도 돈다(전체 검사만으로는 test-check.py가 돌지 않는다).
        # check.yml은 test-check.py의 workflow- 경우가 시험하므로 바뀌면 회귀 전체도 돈다(#426)
        if case in ("affected-check-script-widens", "affected-github-widens"):
            assert plan["checks"]["scripts"], f"check.sh로 넓혔는데 검사 스크립트 회귀를 켜지 않음: {enabled}"
        # 시험하지 않는 .github 파일은 검사 스크립트가 아니므로 지도와 함께 바뀌어도 넓힌 실행에서 선택 검사만 돈다(#420)
        if case == "affected-map-github":
            assert not plan["checks"]["scripts"] and plan["selection"] == ["affected-real-map", "safety-", "optin-real"], \
                f"지도와 .github만 바뀌었는데 선택 검사가 아님: {enabled} {plan['selection']}"
        assert {"selectedSuites", "totalSuites"} <= set(plan["counts"]) and plan["counts"]["totalSuites"] == 9, \
            f"Suite 수 누락: {plan['counts']}"
        if case == "affected-safety-map":
            assert any("안전 시험" in note for note in plan["notes"]), "지도의 안내를 출력하지 않음"
            assert plan.get("required") == ["합성 필수 검사를 돌리세요"], f"지도의 필수 검사 누락: {plan.get('required')}"
        # 사람이 읽는 출력: 기본 형식은 이유와 필터를 몇 줄로 보인다.
        human = run_affected(root, "--files", *files)
        assert human.returncode == 0 and ("범위" in human.stdout), f"사람용 출력 누락\n{human.stdout}{human.stderr}"


def check_affected_extra(case):
    with tempfile.TemporaryDirectory(prefix="djc-affected-") as directory:
        root = Path(directory)
        if case == "affected-map-missing-suite":
            make_synthetic_repo(root, SYNTHETIC_MAP + "\ngroup stale\nwhen Sources/DJCDomain/Foo.swift\nsuite DJCDomainTests.GoneTests\n")
            result = run_affected(root, "--files", "Sources/DJCDomain/Foo.swift", "--json")
            assert result.returncode == 2 and "GoneTests" in result.stderr, f"없는 Suite를 지도에서 거부하지 않음\n{result.stdout}{result.stderr}"
        elif case == "affected-map-check-selection":
            # 지도 묶음이 check selection으로 켠 선택 검사도 인자 없이 회귀 전체를 부르지 않는다
            make_synthetic_repo(root, SYNTHETIC_MAP + "\ngroup selection-check\nwhen .editorconfig\ncheck selection\n")
            (root / ".editorconfig").write_text("root = true\n")
            result = run_affected(root, "--check-map")
            assert result.returncode == 0, f"합성 지도를 거부함\n{result.stdout}{result.stderr}"
            plan = affected_json(root, ".editorconfig")
            assert plan["checks"]["selection"] and plan["selection"] == ["affected-real-map", "safety-"], \
                f"지도로 켠 선택 검사의 인자: {plan['checks']} {plan['selection']}"
        elif case == "affected-dump-cache":
            # Package.swift가 같으면 dump-package를 다시 부르지 않고, 바뀌면 다시 만든다.
            make_synthetic_repo(root)
            affected_json(root, "Sources/DJCDomain/Foo.swift")
            affected_json(root, "Tests/DJCDomainTests/FooTests.swift")
            calls = (root / "swift-calls.txt").read_text().splitlines()
            assert calls == ["package dump-package"], f"패키지 그래프를 캐시하지 않음: {calls}"
            (root / "Package.swift").write_text("// 바뀐 합성 패키지\n")
            affected_json(root, "Sources/DJCDomain/Foo.swift")
            assert len((root / "swift-calls.txt").read_text().splitlines()) == 2, "Package.swift가 바뀌었는데 캐시를 씀"
        elif case == "affected-git-base":
            # --base에 준 트리 해시와 작업 트리(스테이지·추적 안 된 파일 포함)를 비교한다.
            make_synthetic_repo(root)
            git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
            subprocess.run(git + ["init", "-q", "-b", "dev"], cwd=root, check=True)
            (root / ".gitignore").write_text("fakebin/\nswift-calls.txt\ndump.json\n.build/\n")
            subprocess.run(git + ["add", "-A"], cwd=root, check=True)
            subprocess.run(git + ["commit", "-qm", "기준"], cwd=root, check=True)
            tree = subprocess.run(["git", "write-tree"], cwd=root, check=True, capture_output=True, text=True).stdout.strip()
            (root / "Sources/DJCDomain/Foo.swift").write_text("public struct Foo {\n    public init() {}\n    // 바꿈\n}\n")
            subprocess.run(["git", "add", "Sources/DJCDomain/Foo.swift"], cwd=root, check=True)
            (root / "Tests/DJCDomainTests/NewTests.swift").write_text("import Testing\nstruct NewTests {\n    @Test func a() {}\n}\n")
            result = run_affected(root, "--base", tree, "--json")
            assert result.returncode == 0, result.stdout + result.stderr
            plan = json.loads(result.stdout)
            assert plan["base"] == tree, f"준 기준을 그대로 쓰지 않음: {plan['base']}"
            assert plan["files"] == ["Sources/DJCDomain/Foo.swift", "Tests/DJCDomainTests/NewTests.swift"], plan["files"]
            assert "DJCDomainTests.NewTests" in plan["suites"], "추적 안 된 새 시험 파일을 고르지 않음"
            # --base가 없으면 dev와의 merge-base를 쓴다.
            plan = json.loads(run_affected(root, "--json").stdout)
            head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True).stdout.strip()
            assert plan["base"] == head, f"기본 기준이 merge-base가 아님: {plan['base']}"
            # 작업 트리 해시: 내용이 같으면 같고, 추적 안 된 파일이 바뀌면 달라진다(통과 기록 재사용 판정).
            first = run_affected(root, "--worktree-tree").stdout.strip()
            assert re.fullmatch(r"[0-9a-f]{40}", first), f"작업 트리 해시 모양: {first!r}"
            assert run_affected(root, "--worktree-tree").stdout.strip() == first, "같은 작업 트리인데 해시가 다름"
            (root / "Tests/DJCDomainTests/NewTests.swift").write_text("import Testing\nstruct NewTests {}\n")
            assert run_affected(root, "--worktree-tree").stdout.strip() != first, "추적 안 된 파일 변경을 해시에 넣지 않음"
            staged = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=root, check=True, capture_output=True, text=True).stdout
            assert staged.split() == ["Sources/DJCDomain/Foo.swift"], f"해시 계산이 실제 index를 바꿈: {staged!r}"
            # 작업 트리 해시를 기준으로 주면 바뀐 파일이 없다(추적 안 된 파일도 기준과 내용이 같으면 바뀐 것이 아니다).
            now = run_affected(root, "--worktree-tree").stdout.strip()
            plan = json.loads(run_affected(root, "--base", now, "--json").stdout)
            assert plan["files"] == [] and plan["scope"] == "none", f"기준과 같은 추적 안 된 파일을 바뀌었다고 봄: {plan['files']}"
            (root / "Tests/DJCDomainTests/NewTests.swift").write_text("import Testing\nstruct NewTests {\n    @Test func b() {}\n}\n")
            (root / "scripts/__pycache__").mkdir()
            (root / "scripts/__pycache__/x.cpython-314.pyc").write_bytes(b"\0")
            plan = json.loads(run_affected(root, "--base", now, "--json").stdout)
            assert plan["files"] == ["Tests/DJCDomainTests/NewTests.swift"], f"바뀐 추적 안 된 파일·파이썬 캐시 판정: {plan['files']}"
        elif case == "affected-map-stale-when":
            # 지도의 when이 어느 파일에도 맞지 않으면(오타·파일 이동) 실패한다. maybe 줄은 맞는 파일이 없어도 된다.
            make_synthetic_repo(root, SYNTHETIC_MAP + "\ngroup stale\nwhen Sources/Moved/Away*.swift\nsuite DJCDomainTests.FooTests\n")
            for arguments in (["--check-map"], ["--base", "HEAD", "--json"]):
                result = run_affected(root, *arguments)
                assert result.returncode == 2 and "Sources/Moved/Away*.swift" in result.stderr, \
                    f"{arguments}: 맞는 파일 없는 when을 거부하지 않음\n{result.stdout}{result.stderr}"
            make_synthetic_repo(root)
            result = run_affected(root, "--check-map")
            assert result.returncode == 0, f"maybe 줄을 거부함\n{result.stdout}{result.stderr}"
        elif case == "affected-git-rename":
            # 파일을 다른 모듈로 옮기면 옛 경로와 새 경로를 모두 바뀐 파일로 본다(옛 모듈의 시험도 고른다).
            make_synthetic_repo(root)
            git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
            subprocess.run(git + ["init", "-q", "-b", "dev"], cwd=root, check=True)
            subprocess.run(git + ["add", "-A"], cwd=root, check=True)
            subprocess.run(git + ["commit", "-qm", "기준"], cwd=root, check=True)
            subprocess.run(git + ["mv", "Sources/DJCApplication/AppThing.swift", "Sources/djc/AppThing.swift"], cwd=root, check=True)
            plan = json.loads(run_affected(root, "--base", "HEAD", "--json").stdout)
            assert plan["files"] == ["Sources/DJCApplication/AppThing.swift", "Sources/djc/AppThing.swift"], \
                f"이름 바꿈의 옛 경로를 빠뜨림: {plan['files']}"
            assert "DJCApplicationTests.AppThingTests" in plan["suites"], f"옛 모듈의 시험을 고르지 않음: {plan['suites']}"
        elif case == "affected-bad-base":
            make_synthetic_repo(root)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            result = run_affected(root, "--base", "no-such-rev", "--json")
            assert result.returncode == 2 and "no-such-rev" in result.stderr, f"없는 기준을 거부하지 않음\n{result.stderr}"
        elif case == "affected-shell-format":
            # check.sh가 eval로 읽는 형식: plan_ 변수만, 값은 따옴표로 감싼다.
            make_synthetic_repo(root)
            result = run_affected(root, "--files", "Sources/DJCDomain/Foo.swift", "--shell")
            assert result.returncode == 0, result.stderr
            names = [line.split("=", 1)[0] for line in result.stdout.splitlines() if "=" in line and not line.startswith(" ")]
            for name in ("plan_scope", "plan_filter", "plan_targets", "plan_products", "plan_checks", "plan_widen", "plan_text"):
                assert name in names, f"{name} 없음: {names}"
            shown = subprocess.run(["/bin/zsh", "-c", 'eval "$1"; print -r -- "$plan_scope|$plan_targets"', "_", result.stdout],
                                   capture_output=True, text=True, check=True).stdout.strip()
            assert shown == "tests|DJCApplicationTests DJCDomainTests", f"eval 결과: {shown!r}"


AFFECTED_EXTRA = ["affected-map-missing-suite", "affected-map-check-selection", "affected-dump-cache", "affected-git-base", "affected-bad-base",
                  "affected-shell-format", "affected-map-stale-when", "affected-git-rename"]


# 선택 실행 Suite(환경 변수가 있어야 도는 시험, scripts/optin-suites.txt). 합성 시험 파일 셋:
# Suite 전체를 거는 것(GatedTests), 시험을 모두 거는 것(CaptureTests), 일부만 거는 것(PartialTests, 선택 실행이 아니다).
OPTIN_FILES = {
    "Tests/RekordboxKitTests/GatedTests.swift": """import Foundation
import Testing
@Suite("합성 선택 실행", .serialized,
       .enabled(if: ProcessInfo.processInfo.environment["DJC_GATED_TESTS"] != nil
                || ProcessInfo.processInfo.environment["DJC_GATED_DB"] != nil))
struct GatedTests {
    @Test func a() {}
}
""",
    "Tests/RekordboxKitTests/CaptureTests.swift": """import Foundation
import Testing
struct CaptureTests {
    @Test(.enabled(if: ProcessInfo.processInfo.environment["DJC_CAPTURE_FIXTURE"] != nil))
    func capture() throws {}
}
""",
    "Sources/RekordboxKit/Orphan.swift": "struct Orphan {}\n",
    "Tests/RekordboxKitTests/PartialTests.swift": """import Foundation
import Testing
struct PartialTests {
    @Test func plain() {}
    @Test(.enabled(if: ProcessInfo.processInfo.environment["DJC_PARTIAL_FIXTURE"] != nil))
    func capture() {}
}
""",
}
SYNTHETIC_OPTIN = """# 합성 선택 실행 목록
regression RekordboxKitTests.GatedTests DJC_GATED_TESTS=1 DJC_GATED_DB=<사본>
tool RekordboxKitTests.CaptureTests DJC_CAPTURE_FIXTURE=<폴더>
"""
GATED = "Tests/RekordboxKitTests/GatedTests.swift"
CAPTURE = "Tests/RekordboxKitTests/CaptureTests.swift"
FOO = "Tests/DJCDomainTests/FooTests.swift"
GATED_WARNING = "GatedTests는 환경 변수가 없어 돌지 않았습니다(DJC_GATED_TESTS=1 또는 DJC_GATED_DB=<사본>)"
GATED_HINT = "GatedTests는 환경 변수가 있어야 돕니다(DJC_GATED_TESTS=1 또는 DJC_GATED_DB=<사본>). 그 변수를 주고 다시 돌리세요"
CAPTURE_HINT = "CaptureTests는 환경 변수가 있어야 돕니다(DJC_CAPTURE_FIXTURE=<폴더>). 그 변수를 주고 다시 돌리세요"
GATED_VARIABLES = {"DJC_GATED_TESTS": None, "DJC_GATED_DB": None, "DJC_CAPTURE_FIXTURE": None}


def optin_repo(root, optin=SYNTHETIC_OPTIN):
    make_synthetic_repo(root, optin=optin, gated=OPTIN_FILES)


# 고르는 쪽: 같이 골라진 선택 실행 Suite가 변수 없이 건너뛰어지면 경고한다. regression만 경고하고(tool은 안 돌아도 회귀가 아니다),
# Suite를 직접 고른 경우만 본다(타깃 통째로 딸려 온 Suite는 세지 않는다).
OPTIN_PLAN_CASES = ["optin-plan-skipped", "optin-plan-alone", "optin-plan-enabled", "optin-plan-empty-value",
                    "optin-plan-tool-silent", "optin-plan-whole-silent", "optin-plan-no-list",
                    "optin-plan-whole-direct", "optin-plan-full-direct"]


def check_optin_plan(case):
    with tempfile.TemporaryDirectory(prefix="djc-optin-plan-") as directory:
        root = Path(directory)
        optin_repo(root, None if case == "optin-plan-no-list" else SYNTHETIC_OPTIN)
        # whole-direct: 직접 고친 Suite가 있는데 같은 타깃이 통째로도 골라진 경우, full-direct: 전체로 넓혀진 경우(둘 다 경고한다)
        files = {"optin-plan-alone": [GATED], "optin-plan-tool-silent": [CAPTURE, FOO],
                 "optin-plan-whole-silent": ["Sources/RekordboxKit/Orphan.swift"],
                 "optin-plan-whole-direct": [GATED, "Sources/RekordboxKit/Orphan.swift"],
                 "optin-plan-full-direct": [GATED, "Package.swift"]}.get(case, [GATED, FOO])
        extra = dict(GATED_VARIABLES)
        if case == "optin-plan-enabled":
            extra["DJC_GATED_DB"] = "/tmp/synthetic.db"
        if case == "optin-plan-empty-value":
            extra["DJC_GATED_TESTS"] = ""   # Swift의 `!= nil`은 빈 값도 켠 것으로 본다
        result = run_affected(root, "--files", *files, "--json", extra_env=extra)
        assert result.returncode == 0, result.stdout + result.stderr
        plan = json.loads(result.stdout)
        assert plan["scope"] == ("full" if case == "optin-plan-full-direct" else "tests"), plan["scope"]
        if case == "optin-plan-whole-direct":
            assert plan["wholeTargets"] == ["RekordboxKitTests"] and plan["suites"] == ["RekordboxKitTests.GatedTests"], plan
        expected = [GATED_WARNING] if case in ("optin-plan-skipped", "optin-plan-alone", "optin-plan-whole-direct",
                                               "optin-plan-full-direct") else []
        assert len(plan["skipped"]) == len(expected), f"건너뜀 경고 불일치: {plan['skipped']}"
        for want, line in zip(expected, plan["skipped"]):
            assert want in line, f"경고 문장 불일치: {plan['skipped']}"
        human = run_affected(root, "--files", *files, extra_env=extra).stdout
        assert ("건너뜀: " + GATED_WARNING in human) == bool(expected), f"사람용 출력의 건너뜀 줄 불일치\n{human}"
        shell = run_affected(root, "--files", *files, "--shell", extra_env=extra).stdout
        shown = subprocess.run(["/bin/zsh", "-c", 'eval "$1"; print -r -- "$plan_skipped"', "_", shell],
                               capture_output=True, text=True, check=True).stdout.strip()
        assert (GATED_WARNING in shown) == bool(expected), f"check.sh가 읽는 plan_skipped 불일치: {shown!r}"


# 실패 안내: 고른 필터가 선택 실행 Suite에 맞고 그 변수가 없으면 원인과 할 일을 한 줄로 낸다(--optin-hint).
OPTIN_HINT_CASES = {
    "optin-hint-unset": (r"^(RekordboxKitTests\.(GatedTests)/)", {}, [GATED_HINT]),
    "optin-hint-tool": ("CaptureTests", {}, [CAPTURE_HINT]),
    "optin-hint-both": ("GatedTests|CaptureTests", {}, [GATED_HINT, CAPTURE_HINT]),
    "optin-hint-other-variable": (r"^(RekordboxKitTests\.(GatedTests)/)", {"DJC_GATED_DB": "/tmp/x.db"}, []),
    "optin-hint-other-filter": ("FooTests", {}, []),
    # 시험 이름까지 적은 필터(--quick --filter 'Suite/시험')도 그 Suite에 맞춘다
    "optin-hint-test-name": ("GatedTests/a", {}, [GATED_HINT]),
    "optin-hint-test-name-alt": ("FooTests/x|GatedTests/a", {}, [GATED_HINT]),
    "optin-hint-test-name-other": ("FooTests/x", {}, []),
    "optin-hint-bad-regex": ("(", {}, []),
}


def check_optin_hint(case, test_filter, env, expected):
    with tempfile.TemporaryDirectory(prefix="djc-optin-hint-") as directory:
        root = Path(directory)
        optin_repo(root)
        result = run_affected(root, "--optin-hint", test_filter, extra_env={**GATED_VARIABLES, **env})
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.splitlines() == expected, f"안내 불일치: {result.stdout!r}"
    # 목록 파일이 없으면 안내할 것이 없다(빌드·시험 단계가 이 때문에 깨지지 않는다)
    with tempfile.TemporaryDirectory(prefix="djc-optin-hint-") as directory:
        root = Path(directory)
        make_synthetic_repo(root)
        result = run_affected(root, "--optin-hint", "GatedTests")
        assert result.returncode == 0 and result.stdout == "", f"목록이 없는데 안내함: {result.stdout!r}{result.stderr}"


# 어긋남: 목록과 시험 파일의 `.enabled(if: …environment["…"])`가 다르면 --check-map과 고르기가 종료 코드 2로 끝난다.
def optin_without(*names):
    return "".join(line + "\n" for line in SYNTHETIC_OPTIN.splitlines() if not any(n in line for n in names))


OPTIN_DRIFT_CASES = {
    "optin-drift-ok": (SYNTHETIC_OPTIN, 0, []),
    # Suite 전체를 거는 `@Suite(.enabled(if:))`가 목록에 없다
    "optin-drift-suite-gate-unlisted": (optin_without("GatedTests"), 2, ["GatedTests", "DJC_GATED_TESTS", "optin-suites.txt"]),
    # 시험을 모두 거는 Suite가 목록에 없다
    "optin-drift-tests-gate-unlisted": (optin_without("CaptureTests"), 2, ["CaptureTests", "DJC_CAPTURE_FIXTURE", "optin-suites.txt"]),
    # 목록의 변수가 시험 파일의 조건에 없다
    "optin-drift-variable-missing": (SYNTHETIC_OPTIN.replace("DJC_CAPTURE_FIXTURE=<폴더>", "DJC_CAPTURE_FIXTURE=<폴더> DJC_NOT_THERE=1"), 2,
                                     ["CaptureTests", "DJC_NOT_THERE"]),
    # 시험 파일의 조건에 있는 변수가 목록에 없다
    "optin-drift-variable-unlisted": (SYNTHETIC_OPTIN.replace(" DJC_GATED_DB=<사본>", ""), 2, ["GatedTests", "DJC_GATED_DB"]),
    "optin-drift-missing-suite": (SYNTHETIC_OPTIN + "tool RekordboxKitTests.GoneTests DJC_X=1\n", 2, ["GoneTests"]),
    "optin-drift-bad-kind": (SYNTHETIC_OPTIN.replace("regression", "bogus"), 2, ["bogus", "regression"]),
    "optin-drift-bad-switch": (SYNTHETIC_OPTIN.replace("DJC_GATED_TESTS=1", "DJC_GATED_TESTS"), 2, ["DJC_GATED_TESTS"]),
    "optin-drift-duplicate": (SYNTHETIC_OPTIN + "tool RekordboxKitTests.CaptureTests DJC_CAPTURE_FIXTURE=<폴더>\n", 2, ["CaptureTests", "두 번"]),
    "optin-drift-no-file": (None, 2, ["GatedTests", "optin-suites.txt"]),
    # 파일을 나눠 쓴 Suite(본문과 extension): 조건 없는 시험이 다른 파일에 있으면 선택 실행이 아니다
    "optin-drift-split-partial-ok": (SYNTHETIC_OPTIN, 0, []),
    "optin-drift-split-all-gated": (SYNTHETIC_OPTIN, 2, ["SplitTests", "DJC_SPLIT_FIXTURE"]),
}
SPLIT_BODY = """import Foundation
import Testing
struct SplitTests {
    @Test(.enabled(if: ProcessInfo.processInfo.environment["DJC_SPLIT_FIXTURE"] != nil))
    func capture() {}
}
"""
OPTIN_DRIFT_EXTRA = {
    "optin-drift-split-partial-ok": {
        "Tests/RekordboxKitTests/SplitTests.swift": SPLIT_BODY,
        "Tests/RekordboxKitTests/SplitTests+More.swift": "import Testing\nextension SplitTests {\n    @Test func plain() {}\n}\n"},
    "optin-drift-split-all-gated": {
        "Tests/RekordboxKitTests/SplitTests.swift": SPLIT_BODY,
        "Tests/RekordboxKitTests/SplitTests+More.swift": "import Foundation\nimport Testing\nextension SplitTests {\n"
        "    @Test(.enabled(if: ProcessInfo.processInfo.environment[\"DJC_SPLIT_FIXTURE\"] != nil))\n    func more() {}\n}\n"},
}


def check_optin_drift(case, optin, code, words):
    with tempfile.TemporaryDirectory(prefix="djc-optin-drift-") as directory:
        root = Path(directory)
        optin_repo(root, optin)
        for relative, content in OPTIN_DRIFT_EXTRA.get(case, {}).items():
            (root / relative).write_text(content)
        for arguments in (["--check-map"], ["--base", "HEAD", "--json"]):
            if code == 0 and arguments[0] == "--base":
                continue   # 기준(HEAD)을 풀려면 git 저장소가 필요하다. 어긋남이 없는 쪽은 --check-map만 본다
            result = run_affected(root, *arguments)
            assert result.returncode == code, f"{arguments}: 종료코드 {result.returncode}, 기대값 {code}\n{result.stdout}{result.stderr}"
            for word in words:
                assert word in result.stderr, f"{arguments}: 안내에 {word!r} 없음\n{result.stderr}"
        if code == 0:
            assert "optin-suites.txt" in run_affected(root, "--check-map").stdout, "--check-map이 선택 실행 목록을 확인했다고 알리지 않음"


# check.sh: 선택 실행 Suite만 골라졌을 때의 실패 안내, 함께 골라졌을 때의 경고. 가짜 swift test의 all-skipped는 시험을 모두 건너뛴다.
# (인자, 바뀐 파일, 가짜 명령 동작, 환경 변수, 종료코드, 출력에 있어야 할 말, 출력에 없어야 할 말)
OPTIN_CHECK_CASES = {
    "optin-changed-alone": (["--changed"], [GATED], "all-skipped", {}, 1,
                            ["실제로 완료한 시험이 없습니다", GATED_HINT], ["필터를 확인하세요"]),
    "optin-changed-alone-enabled": (["--changed"], [GATED], "ok", {"DJC_GATED_TESTS": "1"}, 0, ["✔ 통과: changed"], ["건너뜀"]),
    "optin-changed-tool-alone": (["--changed"], [CAPTURE], "all-skipped", {}, 1,
                                 ["실제로 완료한 시험이 없습니다", CAPTURE_HINT], ["필터를 확인하세요"]),
    "optin-changed-with-others": (["--changed"], [GATED, FOO], "ok", {}, 0,
                                  ["⚠ 건너뜀: " + GATED_WARNING, "✔ 통과: changed"], []),
    "optin-changed-tool-with-others": (["--changed"], [CAPTURE, FOO], "ok", {}, 0, ["✔ 통과: changed"], ["건너뜀"]),
    "optin-changed-other-all-skipped": (["--changed"], [FOO], "all-skipped", {}, 1,
                                        ["실제로 완료한 시험이 없습니다. 필터를 확인하세요"], ["환경 변수가 있어야"]),
    "optin-quick-alone": (["--quick", "--filter", "GatedTests"], [], "all-skipped", {}, 1,
                          ["실제로 완료한 시험이 없습니다", GATED_HINT], ["필터를 확인하세요"]),
    "optin-quick-enabled": (["--quick", "--filter", "GatedTests"], [], "ok", {"DJC_GATED_DB": "x"}, 0, ["✔ 통과: quick"], ["건너뜀"]),
}


def check_optin_check(case, arguments, changed, mode, extra, expected, words, absent):
    with tempfile.TemporaryDirectory(prefix="djc-optin-check-") as directory:
        root = Path(directory)
        prepare(root)
        optin_repo(root)
        env = check_env(root, mode, CHANGED="\n".join(changed), **extra)
        for name in GATED_VARIABLES:
            if name not in extra:
                env.pop(name, None)
        result = run_check(root, env, *arguments)
        output = result.stdout + result.stderr
        assert result.returncode == expected, f"종료코드 {result.returncode}, 기대값 {expected}\n{output}"
        for word in words:
            assert word in output, f"출력에 {word!r} 없음\n{output}"
        for word in absent:
            assert word not in output, f"출력에 {word!r}가 있으면 안 됨\n{output}"
        if case == "optin-changed-with-others":
            run, = (root / ".build/check-logs").glob("run.*")
            plan = json.loads((run / "affected.json").read_text())
            assert len(plan["skipped"]) == 1 and GATED_WARNING in plan["skipped"][0], f"affected.json의 skipped: {plan['skipped']}"
            assert "건너뜀: " + GATED_WARNING in (run / "affected.txt").read_text(), "고른 범위 기록에 건너뜀 줄이 없음"


# 저장소의 실제 목록: LayoutRecomputeTests가 regression으로 있고, 그 변수가 없으면 고르는 쪽이 경고하고 실패 안내를 낸다(#267).
def check_optin_real(case):
    root = Path(__file__).resolve().parent.parent
    layout = "Tests/DJCrateTests/LayoutRecomputeTests.swift"
    warning = "LayoutRecomputeTests는 환경 변수가 없어 돌지 않았습니다(DJC_LAYOUT_RECOMPUTE_TESTS=1 또는 DJC_LAYOUT_BENCHMARK_DB=<사본>)"
    hint = "LayoutRecomputeTests는 환경 변수가 있어야 돕니다(DJC_LAYOUT_RECOMPUTE_TESTS=1 또는 DJC_LAYOUT_BENCHMARK_DB=<사본>). 그 변수를 주고 다시 돌리세요"
    environment = {k: v for k, v in os.environ.items() if k not in ("DJC_LAYOUT_RECOMPUTE_TESTS", "DJC_LAYOUT_BENCHMARK_DB")}
    hinted = subprocess.run([sys.executable, str(AFFECTED), "--optin-hint", r"^(DJCrateTests\.(LayoutRecomputeTests)/)"], cwd=root,
                            capture_output=True, text=True, timeout=60, env=environment)
    assert hinted.returncode == 0 and hinted.stdout.splitlines() == [hint], f"실제 목록의 안내: {hinted.stdout!r}{hinted.stderr}"
    # 시험 파일 하나만 바꾼 경우와 다른 Suite와 함께 고른 경우
    for files in ([layout], [layout, "Tests/DJCrateTests/SidebarObservationTests.swift"]):
        planned = subprocess.run([sys.executable, str(AFFECTED), "--files", *files, "--json"], cwd=root, capture_output=True, text=True,
                                 timeout=120, env=environment)
        assert planned.returncode == 0, planned.stderr
        plan = json.loads(planned.stdout)
        assert plan["scope"] == "tests", f"범위 {plan['scope']}"
        assert any(warning in line for line in plan["skipped"]), f"실제 목록으로 경고하지 않음: {plan['skipped']}"
    enabled = subprocess.run([sys.executable, str(AFFECTED), "--files", layout, "--json"], cwd=root, capture_output=True, text=True,
                             timeout=120, env={**environment, "DJC_LAYOUT_RECOMPUTE_TESTS": "1"})
    assert enabled.returncode == 0 and json.loads(enabled.stdout)["skipped"] == [], f"변수를 줬는데 경고함: {enabled.stdout}"


# 화면 문구 파일의 바뀜 → 번역 검사를 고르는지(#245). 카탈로그 키(원문·보간 개수·형식 지정)가 바뀔 수 있으면 고르고,
# 문구 호출 줄의 다른 부분·다른 줄만 바뀌면 고르지 않는다.
UI_BASE = '''struct Prompt {
    let count = 3
    let name = "a"
    var title: String { String(ui: "곡 \\(count)개를 지웠습니다") }
    var body: some View {
        Text(.ui("재생")).font(.title)
    }
    var size: String { String(ui: "크기 \\(ratio, specifier: "%.1f")") }
    var split: String {
        String(
            ui: "나뉜 문구")
    }
    static let usage = String(ui: """
        사용법:
          djc \\(name)
        """)
    let other = 1
    func plays(n: Int) -> String { String(ui: "\\(n)곡") }
    let column = String(localized: "library.plays", defaultValue: "재생 횟수", bundle: UIStrings.bundle)
    let pair = ("ui:", String(ui: "앞에 ui: 글"))
    let mixed = "\\(String(ui: "안쪽 문구"))"
    // 예: String(ui: "주석 문구")
    let link = #/https?://\\S+/#; let linkTitle = String(ui: "링크")
}
'''
UI_ANONYMOUS_BASE = '''struct Counts {
    let items: [Int] = [1]
    var list: some View { ForEach(items, id: \\.self) { Text(.ui("\\($0)곡")) } }
}
'''


def ui_edit(old, new):
    assert old in UI_BASE, f"기준에 없는 줄: {old!r}"
    return UI_BASE.replace(old, new, 1)


# 경우 → (바뀐 파일 내용, None이면 지움; 번역 검사를 골라야 하는지[; 기준 내용, 없으면 UI_BASE])
UI_DIFF_CASES = {
    # 놓치면 안 되는 경우
    "ui-diff-text": (ui_edit('.ui("재생")', '.ui("재생 시작")'), True),
    "ui-diff-add": (ui_edit("    let other = 1\n", '    let other = 1\n    let more = String(ui: "새 문구")\n'), True),
    "ui-diff-remove-last": (ui_edit('        Text(.ui("재생")).font(.title)\n', ""), True),
    "ui-diff-delete-file": (None, True),
    "ui-diff-interpolation-count": (ui_edit('"곡 \\(count)개를', '"곡 \\(count)개를 \\(name)에서'), True),
    "ui-diff-specifier": (ui_edit('"%.1f"', '"%.2f"'), True),
    "ui-diff-literal-space": (ui_edit('"곡 \\(count)개를', '"곡  \\(count)개를'), True),
    # 여러 줄 문자열 안의 줄에는 String(ui:)가 없다
    "ui-diff-multiline-text": (ui_edit("djc \\(name)\n", "djc \\(name) [옵션]\n"), True),
    "ui-diff-multiline-add-line": (ui_edit("          djc \\(name)\n", "          djc \\(name)\n          djc help\n"), True),
    # 여러 줄에 걸친 호출의 문구만 바뀜(ui: 줄이 아닌 줄)
    "ui-diff-split-call-text": (ui_edit('String(\n            ui: "나뉜 문구")', 'String(\n            ui:\n                "바뀐 문구")'), True),
    "ui-diff-join-with-text": (ui_edit('String(\n            ui: "나뉜 문구")', 'String(ui: "합친 문구")'), True),
    # 판단(#245): diff로는 보간 식의 형을 모른다(Int `%lld` → String `%@`). 놓치지 않는 쪽을 골라 식이 바뀌면 고른다.
    "ui-diff-interpolation-rename": (ui_edit('"곡 \\(count)개를', '"곡 \\(label)개를'), True),
    "ui-diff-broken-literal": (ui_edit('.ui("재생")', '.ui("재생)'), True),
    # 같은 파일에서 보간 식의 형이 바뀜(식은 그대로): 보간에 쓴 이름이 든 줄이 바뀌면 고른다
    "ui-diff-type-elsewhere": (ui_edit("let count = 3", 'let count = "3"'), True),
    "ui-diff-type-same-line": (ui_edit("plays(n: Int)", "plays(n: String)"), True),
    # 키를 따로 준 문구(키·원문)와 .ui 밖 지역화 문구(번역 검사가 막는다)
    "ui-diff-explicit-default": (ui_edit('defaultValue: "재생 횟수"', 'defaultValue: "재생 수"'), True),
    "ui-diff-explicit-key": (ui_edit('"library.plays"', '"library.playCount"'), True),
    "ui-diff-misplaced-text": (ui_edit('        Text(.ui("재생")).font(.title)\n', '        Text(.ui("재생")).font(.title)\n        Text("새 문구")\n'), True),
    "ui-diff-badge": (ui_edit('Text(.ui("재생")).font(.title)', 'Text(.ui("재생")).badge("새")'), True),
    "ui-diff-regex-literal": (ui_edit('String(ui: "링크")', 'String(ui: "주소")'), True),
    # 이름 없는 보간(`$0`)은 선언을 이름으로 못 찾으므로 그 파일의 문구 밖 줄이 바뀌면 고른다
    "ui-diff-anonymous-type": (UI_ANONYMOUS_BASE.replace("[Int]", "[String]"), True, UI_ANONYMOUS_BASE),
    # 일반 문자열 안의 ui: 글자, 일반 문자열 보간 안의 문구
    "ui-diff-string-mentions-ui": (ui_edit('"앞에 ui: 글"', '"뒤에 ui: 글"'), True),
    "ui-diff-inside-interpolation": (ui_edit('"안쪽 문구"', '"안쪽 문구 바뀜"'), True),
    # 고르지 않아야 하는 경우
    "ui-diff-modifier": (ui_edit(".font(.title)", ".font(.body)"), False),
    "ui-diff-other-line": (ui_edit("let other = 1", "let other = 2"), False),
    "ui-diff-indent": (ui_edit('        Text(.ui("재생"))', '            Text(.ui("재생"))'), False),
    "ui-diff-split-line": (ui_edit('Text(.ui("재생")).font(.title)', 'Text(.ui("재생"))\n            .font(.title)'), False),
    "ui-diff-join-line": (ui_edit('String(\n            ui: "나뉜 문구")', 'String(ui: "나뉜 문구")'), False),
    "ui-diff-interpolation-space": (ui_edit('"곡 \\(count)개를', '"곡 \\( count )개를'), False),
    "ui-diff-comment": (ui_edit('"주석 문구"', '"주석 문구 바뀜"'), False),
    "ui-diff-duplicate": (ui_edit("    let other = 1\n", '    let other = 1\n    let again = String(ui: "재생")\n'), False),
    "ui-diff-multiline-reindent": (ui_edit('String(ui: """\n        사용법:\n          djc \\(name)\n        """)',
                                           'String(ui: """\n            사용법:\n              djc \\(name)\n            """)'), False),
}


def check_ui_diff(case, content, expected, base=UI_BASE):
    with tempfile.TemporaryDirectory(prefix="djc-affected-") as directory:
        root = Path(directory)
        make_synthetic_repo(root)
        path = root / "Sources/DJCApplication/Prompt.swift"
        path.write_text(base)
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.run(git + ["init", "-q", "-b", "dev"], cwd=root, check=True)
        subprocess.run(git + ["add", "-A"], cwd=root, check=True)
        subprocess.run(git + ["commit", "-qm", "기준"], cwd=root, check=True)
        if content is None:
            path.unlink()
        else:
            path.write_text(content)
        result = run_affected(root, "--base", "HEAD", "--json")
        assert result.returncode == 0, f"종료코드 {result.returncode}\n{result.stdout}{result.stderr}"
        plan = json.loads(result.stdout)
        assert plan["files"] == ["Sources/DJCApplication/Prompt.swift"], f"바꾼 파일 목록: {plan['files']}"
        chosen = plan["checks"]["translations"]
        assert chosen == expected, f"번역 검사 {'고름' if chosen else '안 고름'}, 기대값 {'고름' if expected else '안 고름'}"


def check_real_map():
    """저장소의 test-map.txt가 지금 Tests/에 있는 Suite만 적고, 쓰기 커버리지 묶음이 check.sh 쓰기 정규식과 같은 파일을 고르는지."""
    root = Path(__file__).resolve().parent.parent
    result = subprocess.run([sys.executable, str(AFFECTED), "--check-map"], cwd=root, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, f"지도 검사 실패\n{result.stdout}{result.stderr}"
    # check.sh 커버리지 awk에서 쓰기 그룹 조건(`add("쓰기"` 앞의 `$1 ~ /…/`들)을 읽는다.
    block = SOURCE.read_text().split('add("쓰기"', 1)[0].rsplit("if ($1 ~ /", 1)[1]
    patterns = []
    for chunk in ("$1 ~ /" + block).split("$1 ~ /")[1:]:
        end = next(i for i in range(len(chunk)) if chunk[i] == "/" and chunk[i - 1] != "\\")
        patterns.append(chunk[:end].replace("\\/", "/"))
    assert len(patterns) == 4, f"check.sh 쓰기 정규식을 찾지 못함: {patterns}"
    write_patterns = [re.compile(p) for p in patterns]
    files = sorted(str(p.relative_to(root / "Sources")) for p in (root / "Sources").rglob("*.swift"))
    in_check = {f for f in files if any(p.search(f) for p in write_patterns)}
    listed = subprocess.run([sys.executable, str(AFFECTED), "--list-check", "write-coverage", "--files",
                             *("Sources/" + f for f in files)], cwd=root, capture_output=True, text=True, timeout=120)
    assert listed.returncode == 0, listed.stderr
    in_map = {line[len("Sources/"):] for line in listed.stdout.splitlines() if line}
    assert in_check == in_map, f"쓰기 그룹이 다름: check.sh에만 {sorted(in_check - in_map)}, 지도에만 {sorted(in_map - in_check)}"


# 바꾼 파일 → 반드시 함께 골라야 할 Suite(또는 타깃 전체). 전체 검사로 넓혀져도 된다.
REAL_SAFETY_CASES = {
    # P0-1: djc lab의 임시 폴더 밖 거부(프로세스로 시험해 기호 grep에 걸리지 않는다)
    "safety-usb-scratch": ("Sources/DJCStorage/Usb/UsbScratchPath.swift", [
        "DJCStorageTests.UsbScratchPathTests", "djcTests.UsbSettingLabTests", "djcTests.UsbPlanLabTests",
        "djcTests.UsbExportCommandTests", "djcTests.UsbCommandTests", "djcTests.CLIRefusalTests"]),
    # P0-2: 실물 USB 동의 관문 → CLI·앱의 실물 거부
    "safety-usb-physical": ("Sources/DJCDomain/Usb/UsbPhysicalWriteGate.swift", [
        "DJCDomainTests.UsbPhysicalWriteGateTests", "djcTests.UsbCommandTests", "djcTests.UsbEditCommandTests",
        "DJCrateTests.UsbWriteCoordinatorTests", "DJCrateTests.UsbExportSheetModelTests", "RekordboxKitTests.UsbWriteGuardTests"]),
    "safety-usb-live-db": ("Sources/RekordboxKit/Usb/UsbLiveDatabase.swift", [
        "RekordboxKitTests.UsbWriteGuardTests", "djcTests.UsbCommandTests", "DJCrateTests.UsbWriteCoordinatorTests"]),
    # P0-3: djc 명령은 문자열 명령 이름으로 닿는다 → djcTests 전체
    "safety-djc-command": ("Sources/djc/Commands/MainCommands.swift", ["djcTests"]),
    "safety-djc-lab": ("Sources/djc/Lab/UsbImageLab.swift", ["djcTests", "DJCStorageTests.UsbScratchPathTests"]),
    # P0-4: 쓰기 관문의 보고·백업 값
    "safety-domain-rekordbox": ("Sources/DJCDomain/Rekordbox/RekordboxWriteReport.swift", [
        "RekordboxKitTests.RealLibraryProtectionTests", "RekordboxKitTests.WriteGuardTests",
        "RekordboxKitTests.RekordboxBackupTests", "RekordboxKitTests.RekordboxRestoreChainTests", "DJCrateTests.RestoreTargetTests"]),
    "safety-rekordboxkit": ("Sources/RekordboxKit/PointSnapshot/RekordboxPointSnapshot.swift", [
        "RekordboxKitTests.RealLibraryProtectionTests", "RekordboxKitTests.RekordboxRestoreChainTests"]),
    # P1-3: Suite 없는 시험 도우미 → 그 타깃 전체(복원 세션 시험 포함)
    "safety-test-helper": ("Tests/DJCApplicationTests/ReflectionFakes.swift", ["DJCApplicationTests"]),
    # P1-4: 어댑터의 .live는 CLI가 프로세스로 쓴다
    "safety-adapters-cli": ("Sources/DJCAdapters/Library/DraftStore+Live.swift", ["djcTests"]),
    # P2-8: 쓰기·복원 대상을 정하는 조립 지점
    "safety-composition": ("Sources/DJCrate/App/AppComposition.swift", [
        "DJCrateTests.RestoreTargetTests", "RekordboxKitTests.RealLibraryProtectionTests"]),
    "safety-location": ("Sources/DJCAdapters/Library/LibraryLocation+Resolve.swift", [
        "DJCrateTests.RestoreTargetTests", "RekordboxKitTests.RealLibraryProtectionTests", "djcTests"]),
    # 시험 격리(#182·LiveDraftHome)
    "safety-environment": ("Sources/DJCEnvironment/TestProcess.swift", [
        "DJCrateTests.ArtworkReflectionTests", "DJCrateTests.RecoverySheetTests", "RekordboxKitTests.RealLibraryProtectionTests",
        "DJCAdaptersTests.AdapterTestEnvironmentTests"]),
}


def check_real_safety(case, path, required):
    root = Path(__file__).resolve().parent.parent
    if not (root / path).exists():
        raise AssertionError(f"경우의 파일이 없습니다(옮겼으면 REAL_SAFETY_CASES를 고치세요): {path}")
    result = subprocess.run([sys.executable, str(AFFECTED), "--files", path, "--json"], cwd=root, capture_output=True,
                            text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    plan = json.loads(result.stdout)
    if plan["scope"] == "full":
        return
    assert plan["scope"] == "tests", f"범위 {plan['scope']}"
    whole, suites = set(plan["wholeTargets"]), set(plan["suites"])
    missing = [r for r in required if not (r in whole if "." not in r else (r in suites or r.split(".")[0] in whole))]
    assert not missing, f"{path}: 안전 시험을 고르지 않음: {missing}"


def check_write_requirements(path, commands, other_commands):
    root = Path(__file__).resolve().parent.parent
    result = subprocess.run([sys.executable, str(AFFECTED), "--files", path, "--json"], cwd=root,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    plan = json.loads(result.stdout)
    assert plan["checks"]["write-coverage"], path
    required = "\n".join(plan["required"])
    for command in commands:
        assert command in required, f"{path}: 남은 확인 누락: {command!r}\n{required}"
    for command in other_commands:
        assert command not in required, f"{path}: 다른 쓰기의 확인을 안내함: {command!r}\n{required}"


REKORDBOX_WRITE_COMMANDS = ("djc compat", "cue-write", "--dry-run", "grid-write-test", "--write-selftest")
USB_WRITE_COMMANDS = ("usb-image-check", "--usb-selftest")
WRITE_REQUIREMENT_CASES = {
    "safety-require-rekordbox": ("Sources/DJCAdapters/Reflection/RekordboxWriteGate+Live.swift",
                                REKORDBOX_WRITE_COMMANDS, USB_WRITE_COMMANDS),
    "safety-require-usb": ("Sources/DJCAdapters/Usb/UsbLibraryEngine+Writer.swift",
                           USB_WRITE_COMMANDS, REKORDBOX_WRITE_COMMANDS),
}


def check_env(root, case="ok", **extra):
    # GitHub macOS 러너의 로캘(en_US.UTF-8)로 돈다. 이 로캘에서 macOS awk는 한글 문자열을 strcoll로 비교해 모두 같다고 본다
    env = dict(os.environ, PATH=str(root / "bin") + ":" + os.environ["PATH"], CASE=case, HOME=str(root / "home"),
               LEAKS=json.dumps(LEAKS), PREFERENCE_LEAKS=json.dumps(PREFERENCE_LEAKS),
               **{"LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8", **extra})
    for name in ("DJC_TEST_DEFAULTS_PREFIX", "DJC_CHECK_LOG_ROOT", "DJC_CIPHER_STRESS", "DJC_CHECK_VERBOSE",
                 "DJC_HOME", "DJC_REKORDBOX_DIR", "DJC_LAYOUT_RECOMPUTE_TESTS", "DJC_CHECK_TEST_KDF",
                 "DJC_USB_SELFTEST_SCRATCH", "GITHUB_ACTIONS"):
        if name not in extra:
            env.pop(name, None)
    return env


def run_check(root, env, *arguments):
    return subprocess.run(["/bin/zsh", str(root / "scripts/check.sh"), *arguments], cwd=root, env=env,
                          capture_output=True, text=True, timeout=120)


def swift_calls(root):
    calls = root / "calls.txt"
    return calls.read_text().splitlines() if calls.exists() else []


USB_RELEASE_CASES = {
    "usb-release-pass": ("ok", False, 0),
    "usb-release-migration-missing": ("usb-migration-missing", False, 1),
    "usb-release-detach-missing": ("usb-detach-missing", False, 1),
    "usb-release-ci": ("ok", True, 0),
}


def check_usb_release(mode, ci, expected):
    with tempfile.TemporaryDirectory(prefix="djc-check-usb-release-") as directory:
        root = Path(directory)
        env = check_env(root, mode, TMPDIR=str(root), GITHUB_ACTIONS="true" if ci else "")
        prepare(root)
        result = run_check(root, env)
        output = result.stdout + result.stderr
        assert result.returncode == expected, f"종료코드 {result.returncode}, 기대값 {expected}\n{output}"
        calls = [DEBUG, RELEASE, TRANSLATIONS, TEST]
        assert swift_calls(root) == (calls if ci else calls + [USB_SELFTEST]), output
        scratch = (root / "usb-scratch-env.txt").read_text().splitlines()
        if ci:
            assert scratch == ["unset"] and "USB 이미지 자가 테스트" not in output, output
            return
        assert scratch[0] == "unset" and len(scratch) == 2 and Path(scratch[1]).parent == root, scratch
        run, = (root / ".build/check-logs").glob("run.*")
        assert (run / "usb-selftest.log").is_file(), output
        assert (run / "exit-code.txt").read_text().strip() == str(expected), output
        if expected:
            assert "USB 자가 테스트 통과 줄이 없습니다" in output and Path(scratch[1]).is_dir(), output
        else:
            assert "✔ USB 자가 테스트 결과" in output and not Path(scratch[1]).exists(), output


def check_reuse(case):
    """통과 기록(.build/check-logs/last-pass)과 재사용 판정."""
    with tempfile.TemporaryDirectory(prefix="djc-check-reuse-") as directory:
        root = Path(directory)
        prepare(root)
        quick = ["--quick", "--filter", "SampleTests"]
        env = check_env(root, "fail-once" if case == "reuse-after-failure" else "ok")
        first = run_check(root, env, *quick)
        if case == "reuse-after-failure":
            assert first.returncode == 26, f"첫 실행이 실패하지 않음\n{first.stdout}"
            assert not (root / ".build/check-logs/last-pass").exists(), "실패한 실행을 통과로 기록함"
            again = run_check(root, env, *quick)
            assert again.returncode == 0 and "재사용:" not in again.stdout, "실패 뒤 다시 돌리지 않음\n" + again.stdout
            third = run_check(root, env, *quick)
            assert "재사용:" in third.stdout and len(swift_calls(root)) == 4, "통과 뒤 같은 트리를 재사용하지 않음"
            return
        assert first.returncode == 0, first.stdout + first.stderr
        record = (root / ".build/check-logs/last-pass").read_text()
        run, = (root / ".build/check-logs").glob("run.*")
        if case == "reuse-last-pass-format":
            assert record.endswith("\n") and record.count("\n") == 1, f"한 줄이 아님: {record!r}"
            fields = dict(part.split("=", 1) for part in record.rstrip("\n").split("\t"))
            assert list(fields)[:8] == ["v", "mode", "filter", "head", "tree", "key", "log", "seconds"], list(fields)
            assert fields["v"] == "1" and fields["mode"] == "quick" and fields["filter"] == "SampleTests"
            assert fields["head"] == "synthetic-head" and fields["tree"] == "a" * 40, fields
            assert re.fullmatch(r"[0-9a-f]{64}", fields["key"]), fields["key"]
            assert Path(fields["log"]) == run.resolve(), f"로그 폴더가 다름: {fields['log']}"
            assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", fields["time"]), fields["time"]
            # 범위·기준: 훅이 아무것도 고르지 않은 --changed 통과(scope=none)를 가려 볼 수 있게 한다.
            assert fields.get("scope") == "tests" and fields.get("base") == "none", fields
            history = (root / ".build/check-logs/pass-history").read_text()
            assert history == record, "통과 이력에 같은 줄을 남기지 않음"
            return
        if case == "reuse-no-reuse":
            second = run_check(root, env, *quick, "--no-reuse")
        elif case == "reuse-tree-changed":
            (root / "tree.txt").write_text("b" * 40 + "\n")
            second = run_check(root, env, *quick)
        elif case == "reuse-other-filter":
            second = run_check(root, env, "--quick", "--filter", "OtherTests")
        elif case == "reuse-env-differs":
            second = run_check(root, check_env(root, DJC_LAYOUT_RECOMPUTE_TESTS="1"), *quick)
        elif case == "reuse-tree-unknown":
            (root / ".build/check-logs/last-pass").unlink()
            (root / ".build/check-logs/pass-history").unlink()
            (root / "tree.txt").write_text("")
            run_check(root, env, *quick)
            assert not (root / ".build/check-logs/last-pass").exists(), "작업 트리 해시를 모르는데 통과로 기록함"
            second = run_check(root, env, *quick)
            assert "재사용:" not in second.stdout and len(swift_calls(root)) == 6, "작업 트리 해시를 모르는데 재사용함"
            return
        elif case == "reuse-full-covers":
            # 같은 작업 트리의 전체 검사 통과는 --changed만 대신한다. --quick은 필터가 1개 이상 맞는지 봐야 해서
            # 같은 모드·필터의 통과 기록만 재사용한다(0개 맞는 필터는 늘 실패). stress는 늘 다시 돈다.
            make_synthetic_repo(root)
            full = run_check(root, env, "--no-reuse")
            assert full.returncode == 0, full.stdout
            before = len(swift_calls(root))
            changed = run_check(root, check_env(root, CHANGED="Tests/DJCDomainTests/FooTests.swift"), "--changed")
            assert "재사용:" in changed.stdout and len(swift_calls(root)) == before, "전체 통과를 --changed에 재사용하지 않음\n" + changed.stdout
            zero = run_check(root, check_env(root, "zero-tests"), "--quick", "--filter", "NoSuchTests")
            assert zero.returncode == 1 and "재사용:" not in zero.stdout, "0개 맞는 --quick 필터를 전체 통과로 넘김\n" + zero.stdout
            other = run_check(root, env, "--quick", "--filter", "OtherTests")
            assert other.returncode == 0 and "재사용:" not in other.stdout, "다른 필터의 --quick을 전체 통과로 넘김"
            stress = run_check(root, env, "--stress")
            assert "재사용:" not in stress.stdout and len(swift_calls(root)) > before, "stress를 전체 통과로 건너뜀"
            return
        elif case == "reuse-widened-not-full":
            # 넓힌 --changed 통과(릴리스 앱 빌드 뺌)는 다음 --changed만 대신한다. 인자 없는 전체 검사는 다시 돌아 릴리스 앱을 빌드한다.
            make_synthetic_repo(root)
            changed_env = check_env(root, CHANGED="Package.swift")
            widened = run_check(root, changed_env, "--changed", "--no-reuse")
            assert widened.returncode == 0 and RELEASE not in swift_calls(root), widened.stdout
            again = run_check(root, changed_env, "--changed")
            assert "재사용:" in again.stdout, "넓힌 --changed 통과를 같은 --changed에 재사용하지 않음\n" + again.stdout
            full = run_check(root, env)
            assert full.returncode == 0 and "재사용:" not in full.stdout, "넓힌 --changed 통과를 전체 검사로 넘김\n" + full.stdout
            assert swift_calls(root).count(RELEASE) == 1, f"전체 검사가 릴리스 앱을 빌드하지 않음: {swift_calls(root)}"
            return
        elif case == "reuse-tree-moved":
            # 검사 중에 작업 트리가 바뀌면(시작·끝 해시가 다르면) 통과로 기록하지 않는다.
            (root / ".build/check-logs/last-pass").unlink()
            (root / ".build/check-logs/pass-history").unlink()
            moved = run_check(root, check_env(root, "tree-moves"), *quick, "--no-reuse")
            assert moved.returncode == 0, moved.stdout
            assert not (root / ".build/check-logs/last-pass").exists(), "검사 중 바뀐 트리를 통과로 기록함"
            assert "작업 트리가 바뀌" in moved.stdout + moved.stderr, "기록하지 않은 이유를 알리지 않음\n" + moved.stdout
            return
        assert second.returncode == 0, second.stdout + second.stderr
        assert "재사용:" not in second.stdout, f"{case}: 다시 돌려야 하는데 재사용함\n{second.stdout}"
        assert len(swift_calls(root)) == 4, f"{case}: 다시 돌리지 않음: {swift_calls(root)}"


REUSE_CASES = ["reuse-no-reuse", "reuse-tree-changed", "reuse-other-filter", "reuse-env-differs", "reuse-after-failure",
               "reuse-tree-unknown", "reuse-full-covers", "reuse-last-pass-format", "reuse-tree-moved", "reuse-widened-not-full"]


SOURCES = "build --enable-code-coverage"


def build_target(target):
    return f"build --target {target} --enable-code-coverage"


# scripts/check.sh --changed: (인자, 바뀐 파일, 가짜 명령 동작, 종료코드, swift 호출, 출력에 있어야 할 말)
CHANGED_CASES = {
    "changed-test-file": (["--changed"], ["Tests/DJCDomainTests/FooTests.swift"], "ok", 0,
                          [SOURCES, build_target("DJCDomainTests"), TEST + r" --filter ^(DJCDomainTests\.(FooTests)/)"],
                          ["범위", "DJCDomainTests.FooTests", "통과: changed", "기준: synthetic-base"]),
    "changed-base": (["--changed", "--base", "abc123"], ["Tests/DJCDomainTests/FooTests.swift"], "ok", 0,
                     [SOURCES, build_target("DJCDomainTests"), TEST + r" --filter ^(DJCDomainTests\.(FooTests)/)"], ["abc123"]),
    "changed-no-reuse": (["--changed", "--no-reuse", "--base", "abc123"], ["Tests/DJCDomainTests/FooTests.swift"], "ok", 0,
                         [SOURCES, build_target("DJCDomainTests"), TEST + r" --filter ^(DJCDomainTests\.(FooTests)/)"], ["abc123"]),
    "changed-docs": (["--changed"], ["docs/ci.md"], "ok", 0, [], ["빌드·시험 없음", "통과: changed"]),
    "changed-docs-checker": (["--changed"], ["docs/ci.md"], "ok", 0, [], ["문서 검사 통과", "check-prose.py 합성 출력"]),
    "changed-docs-checker-fail": (["--changed"], ["docs/ci.md"], "ok", 1, [], ["문서 검사 실패"]),
    # 시험 지도·선택 실행 목록만 바뀌면 회귀 전체 대신 안전 시험 선택 검사만 돈다(#420). 인자는 CHANGED_SCRIPT_CALLS
    "changed-scripts": (["--changed"], ["scripts/test-map.txt"], "ok", 0, [], ["안전 시험 선택", "통과: changed"]),
    "changed-optin-only": (["--changed"], ["scripts/optin-suites.txt"], "ok", 0, [], ["안전 시험 선택", "통과: changed"]),
    "changed-map-and-optin": (["--changed"], ["scripts/test-map.txt", "scripts/optin-suites.txt"], "ok", 0, [],
                              ["안전 시험 선택", "통과: changed"]),
    "changed-map-with-script": (["--changed"], ["scripts/test-map.txt", "scripts/optin-suites.txt", "scripts/ci-base.sh"], "ok", 0, [],
                                ["검사 스크립트 회귀: 1개 중 1개 통과", "통과: changed"]),
    # 넓힌 --changed는 전체 시험·경계·번역·문서·커버리지를 돌되 릴리스 앱 빌드는 뺀다(릴리스 검사의 몫)
    "changed-widen": (["--changed"], ["Package.swift"], "ok", 0, [DEBUG, TRANSLATIONS, TEST],
                      ["전체 검사로 넓힙니다", "Package.swift", "목표 60%", "통과: full", RELEASE_LATER]),
    "changed-widen-release-fail": (["--changed"], ["Package.swift"], "release-fail", 0, [DEBUG, TRANSLATIONS, TEST],
                                   ["통과: full", RELEASE_LATER]),
    "changed-widen-scripts": (["--changed"], ["Package.swift", "scripts/test-map.txt"], "ok", 0, [DEBUG, TRANSLATIONS, TEST],
                              ["전체 검사로 넓힙니다", "안전 시험 선택", "check-docs.py 합성 출력", "통과: full"]),
    # 시험하지 않는 .github 파일로 넓혀도 검사 스크립트 쪽 변경이 지도뿐이면 선택 검사만 돈다. check.sh·check.yml로 넓히면 회귀 전체가 돈다
    "changed-widen-github-map": (["--changed"], [".github/pull_request_template.md", "scripts/test-map.txt"], "ok", 0,
                                 [DEBUG, TRANSLATIONS, TEST], ["전체 검사로 넓힙니다", "안전 시험 선택", "통과: full"]),
    "changed-widen-check-script-map": (["--changed"], ["scripts/check.sh", "scripts/test-map.txt"], "ok", 0,
                                       [DEBUG, TRANSLATIONS, TEST],
                                       ["전체 검사로 넓힙니다", "검사 스크립트 회귀: 1개 중 1개 통과", "통과: full"]),
    "changed-widen-check-script": (["--changed"], ["scripts/check.sh"], "ok", 0, [DEBUG, TRANSLATIONS, TEST],
                                   ["전체 검사로 넓힙니다", "검사 스크립트 회귀: 1개 중 1개 통과", "통과: full"]),
    "changed-widen-workflow": (["--changed"], [".github/workflows/check.yml"], "ok", 0, [DEBUG, TRANSLATIONS, TEST],
                               ["전체 검사로 넓힙니다", "검사 스크립트 회귀: 1개 중 1개 통과", "통과: full"]),
    "changed-imports-script": (["--changed"], ["scripts/check-imports.py"], "ok", 0, [],
                               ["모듈 경계 규칙: 위반 0개", "검사 스크립트 회귀: 1개 중 1개 통과", "통과: changed"]),
    "changed-selection": (["--changed"], ["Tests/DJCDomainTests/FooTests.swift"], "ok", 0,
                          [SOURCES, build_target("DJCDomainTests"), TEST + r" --filter ^(DJCDomainTests\.(FooTests)/)"],
                          ["안전 시험 선택", "검사 스크립트 회귀: 1개 중 1개 통과", "통과: changed"]),
    "changed-widen-selection": (["--changed"], ["Package.swift", "Tests/DJCDomainTests/FooTests.swift"], "ok", 0,
                                [DEBUG, TRANSLATIONS, TEST], ["전체 검사로 넓힙니다", "안전 시험 선택", "통과: full"]),
    "changed-write": (["--changed"], ["Sources/RekordboxKit/RekordboxWriter.swift"], "ok", 0,
                      [SOURCES, build_target("RekordboxKitTests"), TEST + r" --filter ^(RekordboxKitTests\.)"],
                      ["목표 80%", "rekordbox-safety", "쓰기 관문을 바꿨으면", "⚠ 남은 필수 검사: 합성 필수 검사를 돌리세요"]),
    "changed-write-low": (["--changed"], ["Sources/RekordboxKit/RekordboxWriter.swift"], "low-coverage", 1,
                          [SOURCES, build_target("RekordboxKitTests"), TEST + r" --filter ^(RekordboxKitTests\.)"], ["✘ 쓰기"]),
    "changed-translations": (["--changed"], ["Sources/DJCrate/Resources/Localizable.xcstrings"], "ok", 0,
                             [SOURCES, build_target("DJCDomainTests"), TEST + r" --filter ^(DJCDomainTests\.(DomainMiscTests)/)",
                              TRANSLATIONS], ["번역"]),
    "changed-djc-product": (["--changed"], ["Sources/djcExecutable/main.swift"], "ok", 0,
                            [SOURCES, build_target("djcTests"), TEST + r" --filter ^(djcTests\.)"], ["djc-process"]),
    "changed-build-only": (["--changed"], ["Tests/DJCDomainTests/GoneTests.swift"], "ok", 0, [DEBUG], ["빌드만"]),
    "changed-build-fail": (["--changed"], ["Tests/DJCDomainTests/FooTests.swift"], "debug-fail", 23,
                           [SOURCES], ["합성 출력"]),
    "changed-test-fail": (["--changed"], ["Tests/DJCDomainTests/FooTests.swift"], "test-fail", 26,
                          [SOURCES, build_target("DJCDomainTests"), TEST + r" --filter ^(DJCDomainTests\.(FooTests)/)"],
                          ["실패한_시험", "FooTests.swift:3:5", "error: 합성 테스트 실패"]),
    "changed-user-leak": (["--changed"], ["Tests/DJCDomainTests/FooTests.swift"], "user-folder-write", 4,
                          [SOURCES, build_target("DJCDomainTests"), TEST + r" --filter ^(DJCDomainTests\.(FooTests)/)"], ["DJC_HOME 밖"]),
    "changed-preferences-leak": (["--changed"], ["Tests/DJCDomainTests/FooTests.swift"], "preferences-leak", 4,
                                 [SOURCES, build_target("DJCDomainTests"), TEST + r" --filter ^(DJCDomainTests\.(FooTests)/)"],
                                 ["사용자 환경설정 폴더"]),
    "changed-live-write": (["--changed"], ["Tests/DJCDomainTests/FooTests.swift"], "live-library-write", 3,
                           [SOURCES, build_target("DJCDomainTests"), TEST + r" --filter ^(DJCDomainTests\.(FooTests)/)"],
                           ["실제 rekordbox 라이브러리"]),
    "changed-reuse": (["--changed"], ["Tests/DJCDomainTests/FooTests.swift"], "ok", 0,
                      [SOURCES, build_target("DJCDomainTests"), TEST + r" --filter ^(DJCDomainTests\.(FooTests)/)"], ["재사용:"]),
    "changed-filter-rejected": (["--changed", "--filter", "X"], [], "ok", 2, [], []),
    "changed-base-alone": (["--base", "X"], [], "ok", 2, [], []),
    "changed-base-missing": (["--changed", "--base"], [], "ok", 2, [], []),
    "changed-base-option": (["--changed", "--base", "--no-reuse"], [], "ok", 2, [], []),
    "changed-base-empty": (["--changed", "--base", ""], [], "ok", 2, [], []),
    "changed-twice": (["--changed", "--changed"], [], "ok", 2, [], []),
    "changed-quick-base": (["--quick", "--filter", "A", "--base", "X"], [], "ok", 2, [], []),
    "changed-stress": (["--changed", "--stress"], [], "ok", 2, [], []),
}


# scripts/test-check.py를 부를 때의 인자(빈 문자열은 인자 없는 회귀 전체). 여기 없는 경우는 부르지 않아야 한다.
SELECTION = "affected-real-map safety-"
CHANGED_SCRIPT_CALLS = {
    "changed-scripts": [SELECTION + " optin-real"], "changed-optin-only": [SELECTION + " optin-real"],
    "changed-map-and-optin": [SELECTION + " optin-real"], "changed-widen-scripts": [SELECTION + " optin-real"],
    "changed-selection": [SELECTION], "changed-widen-selection": [SELECTION],
    "changed-map-with-script": [""], "changed-widen-github-map": [SELECTION + " optin-real"], "changed-widen-check-script": [""], "changed-widen-workflow": [""],
    "changed-widen-check-script-map": [""], "changed-imports-script": [""],
}


def check_changed(case, arguments, changed, mode, expected, expected_calls, notes):
    with tempfile.TemporaryDirectory(prefix="djc-check-changed-") as directory:
        root = Path(directory)
        prepare(root)
        make_synthetic_repo(root)
        if case.startswith("changed-docs-checker"):
            code = 1 if case.endswith("fail") else 0
            word = "실패" if code else "통과"
            (root / "scripts/check-docs.py").write_text(f"import sys\nprint('문서 검사 {word}')\nsys.exit({code})\n")
        if case in CHANGED_SCRIPT_CALLS:
            (root / "scripts/test-check.py").write_text(
                "import json, sys\nopen('script-calls.txt', 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
                "print('검사 스크립트 회귀: 1개 중 1개 통과')\n")
        env = check_env(root, mode, CHANGED="\n".join(changed))
        result = run_check(root, env, *arguments)
        if case == "changed-reuse":
            result = run_check(root, env, *arguments)
        output = result.stdout + result.stderr
        assert result.returncode == expected, f"종료코드 {result.returncode}, 기대값 {expected}\n{output}"
        assert swift_calls(root) == expected_calls, f"검사 범위 불일치: {swift_calls(root)}\n{output}"
        for note in notes:
            assert note in output, f"출력에 {note!r} 없음\n{output}"
        if expected == 2:
            assert "사용:" in output or "--changed" in output, "잘못된 인자에 사용법을 알리지 않음"
            return
        if case == "changed-reuse":
            assert len(list((root / ".build/check-logs").glob("run.*"))) == 1, "재사용인데 로그 폴더를 만듦"
            return
        # 검사 스크립트가 바뀌면 test-check.py 전체, Swift만 바뀌면 실제 지도 경우만 돈다
        if case in CHANGED_SCRIPT_CALLS:
            lines = (root / "script-calls.txt").read_text().splitlines() if (root / "script-calls.txt").exists() else []
            calls = [json.loads(line) for line in lines]
            want = [expected.split() for expected in CHANGED_SCRIPT_CALLS[case]]
            assert calls == want, f"test-check.py 인자: {calls}, 기대값 {want}"
            # 실제로 돈 단계 이름: 회귀 전체면 검사 스크립트 회귀, 선택 경우면 안전 시험 선택 검사만 timings.tsv에 남는다
            runs = list((root / ".build/check-logs").glob("run.*"))
            stages = [line.split("\t")[0] for line in (runs[0] / "timings.tsv").read_text().splitlines()[1:]] if len(runs) == 1 else []
            full = want == [[]]
            assert ("검사 스크립트 회귀" in stages) == full and any(s.startswith("안전 시험 선택") for s in stages) == (not full), \
                f"timings.tsv 단계: {stages}"
        if case == "changed-docs-checker":
            light = (root / "light-calls.txt").read_text().splitlines()
            assert light == ["check-prose.py --base synthetic-base"], f"문장 검사를 --changed 기준으로 부르지 않음: {light}"
        git_calls = (root / "git-calls.txt").read_text()
        if "--base" in arguments:
            base = arguments[arguments.index("--base") + 1]
            assert f"diff --name-only --no-renames -z {base}" in git_calls and "merge-base" not in git_calls, \
                f"준 기준을 그대로 쓰지 않음\n{git_calls}"
        else:
            assert "merge-base HEAD dev" in git_calls and "diff --name-only --no-renames -z synthetic-base" in git_calls, \
                f"기준을 dev와의 merge-base로 잡지 않음\n{git_calls}"
        runs = list((root / ".build/check-logs").glob("run.*"))
        assert len(runs) == 1, f"로그 폴더 수 {len(runs)}"
        run = runs[0]
        assert (run / "exit-code.txt").read_text().strip() == str(expected), "종료코드 보존 누락"
        assert (run / "affected.json").exists(), "고른 범위를 로그에 남기지 않음"
        summary = output.split("── 검사 요약", 1)[1] if "── 검사 요약" in output else ""
        assert summary and str(run) in summary or run.name in summary, f"요약·로그 폴더 누락\n{output}"
        if expected == 0:
            assert "✔ 통과" in summary, "통과 요약 누락"
        else:
            assert "✘" in summary, "실패 요약 누락"
        if case == "changed-test-fail":
            failure_part = summary
            assert "통과한_시험" not in failure_part, "요약에 통과한 시험까지 넣음"
        if case == "changed-write":
            assert "목표 60%" not in output and "코어" not in output, f"부분 검사에서 코어 커버리지까지 판정함\n{output}"
            assert "남은 필수 검사" in summary, "필수 검사 안내를 요약에 다시 내지 않음"
        if expected_calls and expected_calls[-1].startswith("test"):
            homes = {line.split("\t")[0] for line in (root / "env.txt").read_text().splitlines()}
            rekordbox = {line.split("\t")[1] for line in (root / "env.txt").read_text().splitlines()}
            assert all(h.startswith(str(run.resolve())) for h in homes | rekordbox), \
                f"임시 DJC_HOME·DJC_REKORDBOX_DIR을 주지 않음: {homes} {rekordbox}"
        marker = (root / "kdf-env.txt").read_text().splitlines() if (root / "kdf-env.txt").exists() else []
        assert marker == ["1"] * len(marker), f"--changed 시험이 키 유도 장치 표지를 받지 않음: {marker}"
        info = (run / "run-info.txt").read_text()
        assert "mode=" + ("full" if case.startswith("changed-widen") else "changed") in info, info
        assert "release=off" in info, info
        if not case.startswith("changed-widen"):
            assert RELEASE_LATER not in output, f"넓히지 않은 --changed에 릴리스 빌드 안내를 냄\n{output}"
        assert "requested=changed" in info, info


# 새 워크트리·낡은 번들(#270): swift test --skip-build --filter는 고르지 않은 타깃을 포함해 패키지의 모든 시험 번들을 연다.
# 고른 타깃만 빌드하면 번들이 없는 새 워크트리에서 곧바로 "xctest doesn't exist"로 끝났고, 다른 타깃을 빌드하며 Sparkle.framework가
# 지워지면 이미 있는 DJCrateTests 번들도 열리지 않았다. 합성 패키지에 앱 시험 타깃(DJCrateTests)을 더해 그 둘을 SwiftPM처럼 흉내 낸다.
BUNDLE_TARGETS = ["DJCApplicationTests", "DJCDomainTests", "DJCrateTests", "RekordboxKitTests", "djcTests"]
BUNDLE_FILES = {"Tests/DJCrateTests/CrateTests.swift": "import Testing\nstruct CrateTests {\n    @Test func a() {}\n}\n"}
FOO_FILTER = TEST + r" --filter ^(DJCDomainTests\.(FooTests)/)"
BUNDLE_CASES = {
    # 이미 빌드된 작업 트리: 고른 타깃만 빌드한다(시간이 늘지 않는다)
    "bundles-built": ("Tests/DJCDomainTests/FooTests.swift", [], "", [SOURCES, build_target("DJCDomainTests"), FOO_FILTER], 0, []),
    # 새 워크트리: 없는 번들을 모두 빌드하고, Sparkle을 쓰는 DJCrateTests를 마지막에 빌드한다
    "bundles-fresh": ("Tests/DJCDomainTests/FooTests.swift", BUNDLE_TARGETS, "",
                      [SOURCES, *(build_target(name) for name in ("DJCDomainTests", "DJCApplicationTests", "RekordboxKitTests", "djcTests", "DJCrateTests")),
                       FOO_FILTER], 0, ["더 빌드합니다", "DJCApplicationTests", "djcTests"]),
    "bundles-one-missing": ("Tests/DJCDomainTests/FooTests.swift", ["djcTests"], "",
                            [SOURCES, build_target("DJCDomainTests"), build_target("djcTests"), FOO_FILTER], 0, ["더 빌드합니다: djcTests"]),
    # 고른 타깃을 빌드하며 Sparkle이 지워지면 이미 있는 DJCrateTests 번들을 다시 빌드한다
    "bundles-sparkle-removed": ("Tests/RekordboxKitTests/KitMiscTests.swift", [], "RekordboxKitTests",
                                [SOURCES, build_target("RekordboxKitTests"), build_target("DJCrateTests"),
                                 TEST + r" --filter ^(RekordboxKitTests\.(KitMiscTests)/)"], 0, ["Sparkle.framework"]),
    # 끊긴 빌드가 디렉터리만 남긴 번들(실행 파일 없음)도 없는 번들처럼 다시 빌드한다
    "bundles-hollow": ("Tests/DJCDomainTests/FooTests.swift", [], "",
                       [SOURCES, build_target("DJCDomainTests"), build_target("djcTests"), FOO_FILTER], 0, ["더 빌드합니다: djcTests"], ["djcTests"]),
    # 앱 시험을 골랐어도 빠진 번들을 더 빌드하되 DJCrateTests를 마지막에 둔다
    "bundles-crate-selected": ("Tests/DJCrateTests/CrateTests.swift", ["DJCApplicationTests", "DJCDomainTests", "RekordboxKitTests", "djcTests"],
                               "DJCDomainTests,RekordboxKitTests",
                               [SOURCES, *(build_target(name) for name in ("DJCApplicationTests", "DJCDomainTests", "RekordboxKitTests", "djcTests", "DJCrateTests")),
                                TEST + r" --filter ^(DJCrateTests\.(CrateTests)/)"], 0, ["더 빌드합니다"]),
}


def check_bundles(case, changed, absent, removers, expected_calls, expected, notes, hollow=()):
    with tempfile.TemporaryDirectory(prefix="djc-check-bundles-") as directory:
        root = Path(directory)
        prepare(root)
        make_synthetic_repo(root)
        for relative, content in BUNDLE_FILES.items():
            (root / relative).parent.mkdir(parents=True, exist_ok=True)
            (root / relative).write_text(content)
        dump = json.loads((root / "dump.json").read_text())
        dump["targets"].append({"name": "DJCrateTests", "type": "test", "dependencies": [{"byName": ["DJCrate", None]}]})
        (root / "dump.json").write_text(json.dumps(dump))
        products = root / ".build/out/Products/Debug"
        (products / "DJCrateTests.xctest/Contents/MacOS").mkdir(parents=True)
        (products / "DJCrateTests.xctest/Contents/MacOS/DJCrateTests").write_text("합성 실행 파일")
        for name in absent:
            shutil.rmtree(products / f"{name}.xctest", ignore_errors=True)
        for name in hollow:
            (products / f"{name}.xctest/Contents/MacOS/{name}").unlink()
        if "DJCrateTests" in absent:
            shutil.rmtree(products / "Sparkle.framework")
        env = check_env(root, "ok", CHANGED=changed, SWIFTPM_ALL_BUNDLES="1", SPARKLE_REMOVERS=removers)
        result = run_check(root, env, "--changed")
        output = result.stdout + result.stderr
        assert result.returncode == expected, f"종료코드 {result.returncode}, 기대값 {expected}\n{output}"
        assert swift_calls(root) == expected_calls, f"swift 호출 불일치: {swift_calls(root)}\n{output}"
        for note in notes:
            assert note in output, f"출력에 {note!r} 없음\n{output}"
        if not absent and not hollow and not removers:
            assert "더 빌드" not in output and "Sparkle" not in output, f"이미 빌드된 작업 트리인데 안내를 냄\n{output}"


def check_bundles_quick():
    """--quick은 swift build --build-tests로 모든 번들을 만들어 새 워크트리에서도 이미 깨지지 않는다(이슈 본문은 --quick도 들었다)."""
    with tempfile.TemporaryDirectory(prefix="djc-check-bundles-") as directory:
        root = Path(directory)
        prepare(root)
        make_synthetic_repo(root)
        products = root / ".build/out/Products/Debug"
        for bundle in products.glob("*.xctest"):
            shutil.rmtree(bundle)
        result = run_check(root, check_env(root, "ok", SWIFTPM_ALL_BUNDLES="1"), "--quick", "--filter", "SampleTests")
        assert result.returncode == 0, result.stdout + result.stderr
        assert swift_calls(root) == [DEBUG, QUICK], swift_calls(root)


# 멈춤 감시: (가짜 swift 동작, 환경 변수, 종료코드). 시험 단계가 정한 초 동안 출력을 내지 않으면 끝나지 않은 시험과
# 시험 프로세스의 스택을 남기고 124로 끝난다(CI에서 DJCrateTests가 출력 없이 30분 제한까지 갔다).
STALL_CASES = {
    "stall-test": ("test-stall", {"DJC_CHECK_STALL_SECONDS": "2"}, 124),
    # 정한 초보다 짧은 침묵과 꺼 둔 감시(0)는 기다린다
    "stall-under": ("test-silent", {"DJC_CHECK_STALL_SECONDS": "10"}, 0),
    "stall-off": ("test-silent", {"DJC_CHECK_STALL_SECONDS": "0"}, 0),
    # 빌드 단계는 보지 않는다(릴리스 빌드는 몇 분 동안 출력이 없을 수 있다)
    "stall-build-quiet": ("build-silent", {"DJC_CHECK_STALL_SECONDS": "1"}, 0),
    "stall-invalid": ("ok", {"DJC_CHECK_STALL_SECONDS": "5분"}, 2),
}


def check_stall(case, mode, extra, expected):
    with tempfile.TemporaryDirectory(prefix="djc-check-stall-") as directory:
        root = Path(directory)
        prepare(root)
        started = time.monotonic()
        result = run_check(root, check_env(root, mode, **extra), "--quick", "--filter", "SampleTests")
        output = result.stdout + result.stderr
        assert result.returncode == expected, f"종료코드 {result.returncode}, 기대값 {expected}\n{output}"
        assert time.monotonic() - started < 30, "멈춤 감시가 늦게 끝남"
        if expected == 2:
            assert "DJC_CHECK_STALL_SECONDS" in output and not (root / "calls.txt").exists(), f"틀린 값을 거부하지 않음\n{output}"
            return
        if expected == 0:
            assert "멈춤" not in output, f"멈추지 않은 단계를 멈췄다고 봄\n{output}"
            return
        child = int((root / "child.pid").read_text())
        try:
            os.kill(child, 0)
            os.kill(child, signal.SIGKILL)
            raise AssertionError("TERM을 무시하는 멈춘 시험의 자식 프로세스가 남음(KILL하지 않음)")
        except ProcessLookupError:
            pass
        run, = (root / ".build/check-logs").glob("run.*")
        stall = (run / "stall.txt").read_text()
        for name in ("Test 멈춘_시험()", 'Test "표시 이름 시험"', "Suite 합성Suite", "Test Case '-[DJCrateTests.OldTests testHang]'"):
            assert name in stall, f"끝나지 않은 시험 {name} 누락\n{stall}"
        for name in ("끝난_시험", "Test run"):
            assert name not in stall, f"끝난 시험 {name}을(를) 멈춘 시험으로 적음\n{stall}"
        calls = (root / "sample-calls.txt").read_text().splitlines()
        assert calls and all(re.fullmatch(r"\d+ 5 -file .*stall-sample-\d+\.txt", c) for c in calls), f"sample 인자: {calls}"
        assert list(run.glob("stall-sample-*.txt")), "스택 파일을 로그 폴더에 남기지 않음"
        assert "합성_멈춘_함수" in output, f"스택 요약을 출력하지 않음\n{output}"
        summary = output.split("── 검사 요약", 1)[1] if "── 검사 요약" in output else ""
        assert "✘ 실패" in summary and "멈춘_시험" in summary, f"요약에 멈춘 시험이 없음\n{summary}"
        assert (run / "exit-code.txt").read_text().strip() == "124", "종료코드 보존 누락"


# CI의 --changed 비교 기준(scripts/ci-base.sh): (이벤트 환경, 기대 기준 이름, 기준이 없을 때 이유에 있어야 할 말).
# 기준을 구할 수 없으면 비워서 전체 검사로 넓힌다(조용히 좁히지 않는다).
CI_BASE = Path(__file__).with_name("ci-base.sh")
ZERO = "0" * 40
CI_BASE_CASES = {
    # PR: 체크아웃한 병합 커밋과 PR 기준 브랜치(origin/<base_ref>)의 merge-base
    "ci-base-pr": ({"EVENT": "pull_request", "BASE_REF": "dev"}, "C", ""),
    "ci-base-pr-base-moved": ({"EVENT": "pull_request", "BASE_REF": "dev", "MOVE": "1"}, "C", ""),
    "ci-base-pr-missing": ({"EVENT": "pull_request", "BASE_REF": "nosuch"}, "", "origin/nosuch"),
    # 푸시: 앞 끝(github.event.before)
    "ci-base-push": ({"EVENT": "push", "BEFORE": "B"}, "B", ""),
    "ci-base-push-forced": ({"EVENT": "push", "BEFORE": "B", "FORCED": "true"}, "", "강제"),
    "ci-base-push-new": ({"EVENT": "push", "BEFORE": ZERO}, "", "새 브랜치"),
    "ci-base-push-empty": ({"EVENT": "push", "BEFORE": ""}, "", "새 브랜치"),
    "ci-base-push-not-ancestor": ({"EVENT": "push", "BEFORE": "F"}, "", "조상"),
    "ci-base-push-missing": ({"EVENT": "push", "BEFORE": "1234567890abcdef1234567890abcdef12345678"}, "", "조상"),
    "ci-base-dispatch": ({"EVENT": "workflow_dispatch"}, "", "workflow_dispatch"),
}


def check_ci_base(case, event, expected, reason_word):
    with tempfile.TemporaryDirectory(prefix="djc-ci-base-") as directory:
        root = Path(directory)
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]

        def run(*arguments):
            return subprocess.run(git + list(arguments), cwd=root, check=True, capture_output=True, text=True).stdout.strip()

        def commit(name):
            (root / f"{name}.txt").write_text(name)
            run("add", "-A")
            run("commit", "-qm", name)
            return run("rev-parse", "HEAD")

        run("init", "-q", "-b", "dev")
        shas = {"A": commit("A"), "B": commit("B")}
        run("checkout", "-q", "-b", "feature")
        shas["F"] = commit("F")
        run("checkout", "-q", "dev")
        shas["C"] = commit("C")
        if event["EVENT"] == "pull_request":
            # GitHub가 PR에 체크아웃하는 병합 커밋(첫 부모 = 기준 브랜치 끝, 둘째 부모 = PR 끝)
            run("checkout", "-q", "--detach", shas["C"])
            run("merge", "-q", "--no-ff", "-m", "M", "feature")
            merged, remote_dev = run("rev-parse", "HEAD"), shas["C"]
            if event.get("MOVE"):
                # 병합 커밋을 만든 뒤 기준 브랜치가 앞으로 나간 경우
                run("checkout", "-q", "dev")
                remote_dev = commit("D")
                run("checkout", "-q", "--detach", merged)
            run("update-ref", "refs/remotes/origin/dev", remote_dev)
        values = {name: shas.get(value, value) for name, value in event.items() if name != "MOVE"}
        env = {key: value for key, value in os.environ.items() if key not in ("EVENT", "BASE_REF", "BEFORE", "FORCED")}
        result = subprocess.run(["/bin/bash", str(CI_BASE)], cwd=root, env={**env, **values}, capture_output=True, text=True,
                                timeout=30)
        assert result.returncode == 0, f"종료코드 {result.returncode}\n{result.stdout}{result.stderr}"
        lines = result.stdout.splitlines()
        assert [line.split("=", 1)[0] for line in lines] == ["base", "reason"], f"GITHUB_OUTPUT 모양이 아님: {lines}"
        fields = dict(line.split("=", 1) for line in lines)
        want = shas.get(expected, "")
        assert fields["base"] == want, f"기준 {fields['base']!r}, 기대값 {want!r}\n{result.stdout}{result.stderr}"
        if want:
            assert fields["reason"] == "", f"기준이 있는데 이유를 적음: {fields['reason']}"
        else:
            assert reason_word in fields["reason"], f"넓히는 이유에 {reason_word!r} 없음: {fields['reason']!r}"



# CI 빌드 캐시의 소스 수정 시각(scripts/ci-mtimes.py). 체크아웃은 모든 파일의 수정 시각을 새로 매겨서, 받은 .build가 있어도
# Swift가 다시 컴파일했다(실제 저장소: 같은 내용 새 파일 72초 = cold 65초, 수정 시각을 되돌리면 1초).
# 캐시를 저장할 때 내용 해시와 수정 시각을 적고, 받은 뒤 내용이 같은 파일만 그 시각으로 되돌린다. 바뀐 파일은 새 시각 그대로 다시 컴파일한다.
CI_MTIMES = Path(__file__).with_name("ci-mtimes.py")
CI_MTIMES_CASES = ["ci-mtimes-restore", "ci-mtimes-no-manifest", "ci-mtimes-dirty"]


def check_ci_mtimes(case):
    with tempfile.TemporaryDirectory(prefix="djc-ci-mtimes-") as directory:
        root = Path(directory)
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]

        def run_git(*arguments):
            subprocess.run(git + list(arguments), cwd=root, check=True, capture_output=True, text=True)

        def tool(*arguments):
            result = subprocess.run([sys.executable, str(CI_MTIMES), *arguments], cwd=root, capture_output=True, text=True,
                                    timeout=30)
            assert result.returncode == 0, f"{arguments} 종료코드 {result.returncode}\n{result.stdout}{result.stderr}"
            return result.stdout + result.stderr

        def mtime(name):
            return os.stat(root / name).st_mtime_ns

        files = {"Sources/A/a.swift": "a\n", "Sources/A/b.swift": "b\n", "docs/c.md": "c\n", "run.sh": "#!/bin/sh\n"}
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)
        (root / ".gitignore").write_text(".build/\n")
        run_git("init", "-q", "-b", "dev")
        run_git("add", "-A")
        run_git("commit", "-qm", "기준")
        # 캐시를 만든 실행이 본 수정 시각(서로 다르게)
        built = {name: (1_000_000_000 + 100 * i) * 1_000_000_000 for i, name in enumerate(files)}
        for name, ns in built.items():
            os.utime(root / name, ns=(ns, ns))
        if case == "ci-mtimes-no-manifest":
            out = tool("restore")
            assert "없" in out, f"기록이 없음을 알리지 않음: {out}"
            assert all(mtime(name) == ns for name, ns in built.items()), "기록이 없는데 수정 시각을 바꿈"
            return
        tool("save")
        assert (root / ".build/djc-source-mtimes.tsv").exists(), "기록을 .build에 남기지 않음(캐시와 함께 저장돼야 한다)"
        # 다음 실행: 새 체크아웃(모든 파일이 새 수정 시각), b.swift는 내용이 바뀌고 새 파일 d.swift가 생겼다
        (root / "Sources/A/b.swift").write_text("b2\n")
        (root / "Sources/A/d.swift").write_text("d\n")
        if case == "ci-mtimes-restore":
            run_git("add", "-A")
            run_git("commit", "-qm", "다음")
        else:
            # 커밋하지 않은 작업 트리 변경도 내용으로 본다
            (root / "docs/c.md").write_text("c 고침\n")
        now = time.time_ns()
        for name in list(files) + ["Sources/A/d.swift"]:
            os.utime(root / name, ns=(now, now))
        out = tool("restore")
        same = ["Sources/A/a.swift", "run.sh"] + (["docs/c.md"] if case == "ci-mtimes-restore" else [])
        for name in same:
            assert mtime(name) == built[name], f"내용이 같은 {name}의 수정 시각을 되돌리지 않음"
        for name in ["Sources/A/b.swift", "Sources/A/d.swift"] + ([] if case == "ci-mtimes-restore" else ["docs/c.md"]):
            assert mtime(name) == now, f"바뀐·새 파일 {name}의 수정 시각을 되돌림(다시 컴파일하지 않게 된다)"
        # .gitignore도 내용이 같은 추적 파일이라 함께 되돌린다
        assert f"되돌림 {len(same) + 1}개" in out, f"되돌린 수를 알리지 않음: {out}"


# 넓힌 실행을 두 러너로 나누기(#426): --shard a는 RekordboxKitTests·번역·검사 스크립트 회귀, --shard b는 나머지 시험과
# 모듈 경계·문서·훅·시험 지도 검사를 돈다. 두 러너 모두 모든 시험 번들을 빌드하고(HAR-44) 커버리지 목표는 판정하지 않고
# 이번 시험의 프로파일을 남긴다. 목표는 --merge-coverage가 두 프로파일을 llvm-profdata로 합쳐 전체 검사와 같은 판정으로 본다.
SHARD_A_TEST = TEST + r" --filter ^RekordboxKitTests\."
SHARD_B_TEST = TEST + r" --skip ^RekordboxKitTests\."
# (인자, 바뀐 파일, 가짜 명령 동작, 종료코드, swift 호출, 출력에 있어야 할 말, 없어야 할 말, test-check.py 인자 또는 None)
SHARD_CASES = {
    "shard-coverage-a": (["--coverage", "--shard", "a"], [], "ok", 0, [DEBUG, TRANSLATIONS, SHARD_A_TEST],
                         ["러너 a 프로파일", "✔ 통과: coverage · 러너 a"],
                         ["모듈 경계 규칙: 위반 0개", "check-docs.py 합성 출력", "시험 지도 검사", "목표 80%", "목표 60%"], None),
    "shard-coverage-b": (["--coverage", "--shard", "b"], [], "ok", 0, [DEBUG, SHARD_B_TEST],
                         ["러너 b 프로파일", "모듈 경계 규칙: 위반 0개", "check-docs.py 합성 출력", "시험 지도 검사"],
                         ["번역(", "목표 80%", "목표 60%"], None),
    # 기준이 있어도 check.sh가 바뀌어 넓힌 실행: 검사 스크립트 회귀는 러너 a가 돈다
    "shard-changed-a": (["--changed", "--base", "abc123", "--shard", "a"], ["scripts/check.sh"], "ok", 0,
                        [DEBUG, TRANSLATIONS, SHARD_A_TEST],
                        ["전체 검사로 넓힙니다", "검사 스크립트 회귀: 1개 중 1개 통과", RELEASE_LATER, "changed → full · 러너 a"],
                        ["모듈 경계 규칙: 위반 0개", "check-docs.py 합성 출력", "목표 80%"], [""]),
    "shard-changed-b": (["--changed", "--base", "abc123", "--shard", "b"], ["scripts/check.sh"], "ok", 0, [DEBUG, SHARD_B_TEST],
                        ["전체 검사로 넓힙니다", "모듈 경계 규칙: 위반 0개", "check-prose.py 합성 출력", "changed → full · 러너 b"],
                        ["번역(", "목표 80%"], []),
    "shard-changed-selection-a": (["--changed", "--shard", "a"], ["Package.swift", "Tests/DJCDomainTests/FooTests.swift"], "ok", 0,
                                  [DEBUG, TRANSLATIONS, SHARD_A_TEST], ["전체 검사로 넓힙니다", "안전 시험 선택"],
                                  ["check-docs.py 합성 출력"], [SELECTION]),
    "shard-changed-selection-b": (["--changed", "--shard", "b"], ["Package.swift", "Tests/DJCDomainTests/FooTests.swift"], "ok", 0,
                                  [DEBUG, SHARD_B_TEST], ["전체 검사로 넓힙니다", "check-docs.py 합성 출력"], [], []),
    # 넓히지 않은 --changed는 나누지 않는다(워크플로의 넓힘 판정과 어긋나면 조용히 좁히지 않고 멈춘다)
    "shard-changed-narrow": (["--changed", "--shard", "a"], ["Tests/DJCDomainTests/FooTests.swift"], "ok", 2, [],
                             ["--shard는 전체로 넓힌 실행에만"], [], None),
    "shard-test-fail": (["--coverage", "--shard", "a"], [], "test-fail", 26, [DEBUG, TRANSLATIONS, SHARD_A_TEST],
                        ["실패한_시험", "✘ 실패: coverage · 러너 a"], ["러너 a 프로파일"], None),
    "shard-zero-tests": (["--coverage", "--shard", "b"], [], "zero-tests", 1, [DEBUG, SHARD_B_TEST],
                         ["실제로 완료한 시험이 없습니다"], ["러너 b 프로파일"], None),
    "shard-stale-profile": (["--coverage", "--shard", "a"], [], "stale-profile", 1, [DEBUG, TRANSLATIONS, SHARD_A_TEST],
                            ["커버리지 프로파일이 없습니다"], [], None),
    "shard-bad-value": (["--coverage", "--shard", "c"], [], "ok", 2, [], ["--shard"], [], None),
    "shard-missing-value": (["--coverage", "--shard"], [], "ok", 2, [], ["--shard"], [], None),
    "shard-alone": (["--shard", "a"], [], "ok", 2, [], ["--shard"], [], None),
    "shard-twice": (["--coverage", "--shard", "a", "--shard", "b"], [], "ok", 2, [], ["--shard"], [], None),
    "shard-quick": (["--quick", "--filter", "SampleTests", "--shard", "a"], [], "ok", 2, [], ["--shard"], [], None),
    "shard-release": (["--release", "--shard", "a"], [], "ok", 2, [], ["--shard"], [], None),
    "shard-stress": (["--stress", "--shard", "b"], [], "ok", 2, [], ["--shard"], [], None),
}


def check_shard(case, arguments, changed, mode, expected, expected_calls, notes, absent, script_calls):
    with tempfile.TemporaryDirectory(prefix="djc-check-shard-") as directory:
        root = Path(directory)
        prepare(root)
        make_synthetic_repo(root)
        if script_calls is not None:
            (root / "scripts/test-check.py").write_text(
                "import json, sys\nopen('script-calls.txt', 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
                "print('검사 스크립트 회귀: 1개 중 1개 통과')\n")
        env = check_env(root, mode, **({"CHANGED": "\n".join(changed)} if changed else {}))
        result = run_check(root, env, *arguments)
        output = result.stdout + result.stderr
        assert result.returncode == expected, f"종료코드 {result.returncode}, 기대값 {expected}\n{output}"
        assert swift_calls(root) == expected_calls, f"검사 범위 불일치: {swift_calls(root)}\n{output}"
        for note in notes:
            assert note in output, f"출력에 {note!r} 없음\n{output}"
        for word in absent:
            assert word not in output, f"출력에 {word!r}가 있음\n{output}"
        assert not (root / "xcrun-calls.txt").exists(), "러너 하나의 프로파일로 커버리지를 보고함(목표는 합치기가 본다)"
        if expected == 2:
            assert not list((root / ".build/check-logs").glob("run.*/coverage-shard-*")), "거부한 인자로 프로파일을 남김"
            return
        if script_calls is not None:
            lines = (root / "script-calls.txt").read_text().splitlines() if (root / "script-calls.txt").exists() else []
            want = [expected.split() for expected in script_calls]
            assert [json.loads(line) for line in lines] == want, f"test-check.py 인자: {lines}, 기대값 {want}"
        run, = (root / ".build/check-logs").glob("run.*")
        shard = arguments[arguments.index("--shard") + 1]
        assert (run / "exit-code.txt").read_text().strip() == str(expected), "종료코드 보존 누락"
        assert f"shard={shard}" in (run / "run-info.txt").read_text(), "run-info에 러너를 남기지 않음"
        kept = run / f"coverage-shard-{shard}.profdata"
        if expected == 0:
            # 이번 시험이 만든 프로파일(가짜 swift test가 쓴 내용)을 그대로 남긴다
            assert kept.exists() and kept.read_text() == "합성 프로파일", f"러너 {shard}가 이번 시험의 프로파일을 남기지 않음"
        else:
            assert not kept.exists(), "실패한 러너가 프로파일을 남김"
        # 안전 장치: 임시 DJC_HOME·DJC_REKORDBOX_DIR, 키 유도 장치 표지
        if (root / "env.txt").exists():
            values = {part for line in (root / "env.txt").read_text().splitlines() for part in line.split("\t")}
            assert all(value.startswith(str(run.resolve())) for value in values), f"임시 DJC_HOME·DJC_REKORDBOX_DIR을 주지 않음: {values}"
        marker = (root / "kdf-env.txt").read_text().splitlines() if (root / "kdf-env.txt").exists() else []
        assert marker == ["1"] * len(marker), f"나눈 실행의 시험이 키 유도 장치 표지를 받지 않음: {marker}"
        # 나눈 실행 하나는 전체 검사가 아니다: 통과 기록을 남기지 않는다(다음 --changed·전체 검사가 재사용하면 안 된다)
        assert not (root / ".build/check-logs/last-pass").exists(), "러너 하나의 통과를 통과 기록으로 남김"
        stages = [line.split("\t")[0] for line in (run / "timings.tsv").read_text().splitlines()[1:]]
        light = {"모듈 경계 규칙(import·핵심부 API·빚 목록)", "문서 검사(check-docs)", "훅 검사(test-harness)", "시험 지도 검사(test-map)"}
        assert shard == "a" or not any(s.startswith(("검사 스크립트 회귀", "안전 시험 선택")) for s in stages), \
            f"러너 b가 검사 스크립트 회귀·선택 검사를 돎: {stages}"
        if shard == "a":
            assert not light & set(stages), f"러너 a가 가벼운 검사를 돎: {stages}"
        elif expected == 0:
            assert light <= set(stages), f"러너 b가 가벼운 검사를 빠뜨림: {stages}"


def check_shard_no_reuse():
    """같은 작업 트리의 전체 통과가 있어도 러너는 다시 돈다(그 러너의 프로파일이 있어야 합친다)."""
    with tempfile.TemporaryDirectory(prefix="djc-check-shard-") as directory:
        root = Path(directory)
        prepare(root)
        make_synthetic_repo(root)
        env = check_env(root)
        full = run_check(root, env, "--coverage")
        assert full.returncode == 0 and (root / ".build/check-logs/last-pass").exists(), full.stdout
        before = len(swift_calls(root))
        for _ in range(2):
            again = run_check(root, env, "--coverage", "--shard", "b")
            assert again.returncode == 0 and "재사용:" not in again.stdout, "러너를 통과 기록으로 건너뜀\n" + again.stdout
        assert len(swift_calls(root)) == before + 4, f"러너를 다시 돌리지 않음: {swift_calls(root)}"
        assert len(list((root / ".build/check-logs").glob("run.*/coverage-shard-b.profdata"))) == 2, "러너 프로파일을 남기지 않음"


# --merge-coverage <폴더>: 폴더 아래 두 러너의 프로파일(coverage-shard-a·b.profdata)을 llvm-profdata merge로 합쳐 $PROF에 두고
# 전체 검사와 같은 커버리지 보고·목표(쓰기 80%·코어 60%)를 본다. 시험 번들은 작업 트리의 .build에 있어야 한다(CI는 러너 a의 것을 받는다).
PROFILE = ".build/out/Products/Debug/codecov/default.profdata"
# (러너별 프로파일: 상대 경로 → 내용, 가짜 명령 동작, 종료코드, 출력에 있어야 할 말)
MERGE_CASES = {
    "merge-coverage-ok": ({"a/coverage-shard-a.profdata": "A", "b/run.x/coverage-shard-b.profdata": "B"}, "ok", 0,
                          ["✔ 쓰기", "(파일 66개,", "목표 80%", "목표 60%", "✔ 통과: merge"]),
    "merge-coverage-low": ({"a/coverage-shard-a.profdata": "A", "b/coverage-shard-b.profdata": "B"}, "low-coverage", 1, ["✘ 쓰기"]),
    "merge-coverage-missing-write-file": ({"a/coverage-shard-a.profdata": "A", "b/coverage-shard-b.profdata": "B"},
                                          "missing-write-file", 1, ["쓰기 그룹에 UsbWriter.swift가 없습니다"]),
    "merge-coverage-profdata-fail": ({"a/coverage-shard-a.profdata": "A", "b/coverage-shard-b.profdata": "B"}, "profdata-fail", 35,
                                     ["✘ 커버리지 합치기"]),
    "merge-coverage-missing-b": ({"a/coverage-shard-a.profdata": "A"}, "ok", 1, ["coverage-shard-b.profdata", "0개"]),
    "merge-coverage-two-a": ({"a/coverage-shard-a.profdata": "A", "a2/coverage-shard-a.profdata": "A",
                              "b/coverage-shard-b.profdata": "B"}, "ok", 1, ["coverage-shard-a.profdata", "2개"]),
    "merge-coverage-no-bundles": ({"a/coverage-shard-a.profdata": "A", "b/coverage-shard-b.profdata": "B"}, "ok", 1,
                                  ["커버리지를 읽을 시험 번들이 없습니다"]),
}


def check_merge(case, profiles, mode, expected, notes):
    with tempfile.TemporaryDirectory(prefix="djc-check-merge-") as directory:
        root = Path(directory)
        prepare(root)
        if case == "merge-coverage-no-bundles":
            for bundle in (root / ".build/out/Products/Debug").glob("*Tests.xctest"):
                shutil.rmtree(bundle)
        for relative, content in profiles.items():
            (root / "shards" / relative).parent.mkdir(parents=True, exist_ok=True)
            (root / "shards" / relative).write_text(content)
        result = run_check(root, check_env(root, mode), "--merge-coverage", str(root / "shards"))
        output = result.stdout + result.stderr
        assert result.returncode == expected, f"종료코드 {result.returncode}, 기대값 {expected}\n{output}"
        for note in notes:
            assert note in output, f"출력에 {note!r} 없음\n{output}"
        assert not swift_calls(root), f"합치기가 빌드·시험을 부름: {swift_calls(root)}"
        assert not (root / ".build/check-logs/last-pass").exists(), "합치기를 통과 기록으로 남김"
        run, = (root / ".build/check-logs").glob("run.*")
        assert (run / "exit-code.txt").read_text().strip() == str(expected), "종료코드 보존 누락"
        calls = (root / "xcrun-calls.txt").read_text().splitlines() if (root / "xcrun-calls.txt").exists() else []
        if case in ("merge-coverage-missing-b", "merge-coverage-two-a", "merge-coverage-no-bundles"):
            assert not calls, f"프로파일·번들을 확인하기 전에 합침: {calls}"
            return
        merge = [line for line in calls if line.startswith("llvm-profdata merge")]
        assert len(merge) == 1 and merge[0].endswith(f"-o {PROFILE}"), f"두 프로파일을 $PROF로 합치지 않음: {calls}"
        if case == "merge-coverage-profdata-fail":
            return
        # 지난 프로파일이 아니라 두 러너의 프로파일을 합친 것을 읽는다(a·b 순서)
        assert (root / PROFILE).read_text().strip() == "합친 프로파일: A B", (root / PROFILE).read_text()
        report = [line for line in calls if line.startswith("llvm-cov report")]
        assert len(report) == 1 and f"-instr-profile {PROFILE}" in report[0], f"합친 프로파일로 보고하지 않음: {calls}"
        for bundle in ("DJCDomainTests", "RekordboxKitTests", "djcTests", "DJCApplicationTests"):
            assert f"{bundle}.xctest/Contents/MacOS/{bundle}" in report[0], f"{bundle} 번들을 읽지 않음: {report[0]}"
        if case == "merge-coverage-ok":
            again = run_check(root, check_env(root), "--merge-coverage", str(root / "shards"))
            assert again.returncode == 0 and "재사용:" not in again.stdout, "합치기를 재사용함\n" + again.stdout


MERGE_ARGUMENT_CASES = {
    "merge-coverage-no-folder": ["--merge-coverage"],
    "merge-coverage-empty-folder": ["--merge-coverage", ""],
    "merge-coverage-option-folder": ["--merge-coverage", "--coverage"],
    "merge-coverage-with-mode": ["--coverage", "--merge-coverage", "shards"],
    "merge-coverage-with-shard": ["--merge-coverage", "shards", "--shard", "a"],
    "merge-coverage-extra": ["--merge-coverage", "shards", "more"],
}


def check_merge_arguments(case, arguments):
    with tempfile.TemporaryDirectory(prefix="djc-check-merge-") as directory:
        root = Path(directory)
        prepare(root)
        (root / "shards").mkdir()
        result = run_check(root, check_env(root), *arguments)
        assert result.returncode == 2, f"종료코드 {result.returncode}, 기대값 2\n{result.stdout}{result.stderr}"
        assert not swift_calls(root), "거부한 인자로 빌드함"
        assert not (root / "xcrun-calls.txt").exists(), "거부한 인자로 프로파일을 합침"


# 워크플로(.github/workflows/check.yml)의 넓힌 changed 나누기 단계(#426). 단계의 run 본문을 꺼내 GitHub의 bash(-eo pipefail)로
# 돌리거나, job 사이 연결(출력·산출물 ID·권한)을 글자로 본다. 본문은 ${{ }} 없이 환경 변수만 읽어야 꺼내 돌릴 수 있다.
WORKFLOW = Path(__file__).resolve().parent.parent / ".github/workflows/check.yml"


def workflow_job(name):
    lines = WORKFLOW.read_text(encoding="utf-8").splitlines()
    start = lines.index(f"  {name}:")
    end = next((index for index in range(start + 1, len(lines)) if re.match(r"  [A-Za-z0-9_-]+:\s*$", lines[index])),
               len(lines))
    return "\n".join(lines[start:end])


def workflow_run(marker):
    """marker 줄(앞뒤 공백 뺀 글자: '- &base-step'·'name: …')로 단계를 찾아 그 run: | 본문을 들여쓰기를 걷어 돌려준다."""
    lines = WORKFLOW.read_text(encoding="utf-8").splitlines()
    starts = [index for index, line in enumerate(lines) if line.strip() in (marker, "- " + marker)]
    assert len(starts) == 1, f"워크플로에 {marker!r} 단계가 {len(starts)}개"
    start = starts[0]
    indent = len(lines[start]) - len(lines[start].lstrip()) + (2 if lines[start].strip().startswith("- ") else 0)
    index = start + 1
    while not lines[index].startswith(" " * indent + "run: |"):
        line = lines[index]
        assert not line.strip() or len(line) - len(line.lstrip()) >= indent, f"{marker!r} 단계에 run: | 이 없음"
        assert not line.startswith(" " * (indent - 2) + "- "), f"{marker!r} 단계에 run: | 이 없음"
        index += 1
    body = []
    for line in lines[index + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        body.append(line)
    depth = min(len(line) - len(line.lstrip()) for line in body if line.strip())
    script = "\n".join(line[depth:] for line in body) + "\n"
    assert "${{" not in script, f"{marker!r} 본문이 식(${{{{ }}}})을 직접 씀. 환경 변수로 넘겨야 꺼내 시험할 수 있다"
    return script


def run_workflow_step(marker, env, cwd):
    script = Path(cwd) / "step.sh"
    script.write_text(workflow_run(marker))
    output = Path(cwd) / "github-output.txt"
    output.touch()
    base_env = {key: value for key, value in os.environ.items() if not key.startswith(("GITHUB_", "RUNNER_"))}
    result = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)], cwd=cwd,
                            env={**base_env, "GITHUB_OUTPUT": str(output), "RUNNER_TEMP": str(cwd), **env},
                            capture_output=True, text=True, timeout=60)
    fields = dict(line.split("=", 1) for line in output.read_text().splitlines() if "=" in line)
    return result, fields


# 마지막 집계 job(빌드·테스트·커버리지): (환경, 종료코드, 출력에 있어야 할 말).
# 러너 a가 나눈 실행은 plan·러너 b 성공, 세 job의 같은 비교 기준(리뷰 지적 1), 이번 두 프로파일을 합친 러너가 적어도 하나임을 요구한다.
# 러너 a가 나누지 않은 실행은 plan의 실패·취소·건너뜀이 결과를 바꾸지 않는다(리뷰 지적 3).
GATE_OK = {"VERIFY_RESULT": "success", "PLAN_RESULT": "success", "SHARD_B_RESULT": "skipped",
           "SHARD_A": "", "SHARD_B": "", "PLAN_BASE": "", "VERIFY_BASE": "", "SHARD_B_BASE": "",
           "PROFILE_A": "", "PROFILE_B": "", "MERGED_A": "", "MERGED_B": ""}
GATE_SPLIT = {**GATE_OK, "SHARD_A": "a", "SHARD_B": "b", "SHARD_B_RESULT": "success",
              "PLAN_BASE": "1" * 40, "VERIFY_BASE": "1" * 40, "SHARD_B_BASE": "1" * 40,
              "PROFILE_A": "101", "PROFILE_B": "201", "MERGED_B": "101,201"}
GATE_CASES = {
    "workflow-gate-narrow": (GATE_OK, 0, ["통과"]),
    "workflow-gate-narrow-plan-failure": ({**GATE_OK, "PLAN_RESULT": "failure"}, 0, ["통과"]),
    "workflow-gate-narrow-plan-cancelled": ({**GATE_OK, "PLAN_RESULT": "cancelled"}, 0, ["통과"]),
    "workflow-gate-narrow-plan-skipped": ({**GATE_OK, "PLAN_RESULT": "skipped"}, 0, ["통과"]),
    "workflow-gate-narrow-verify-failure": ({**GATE_OK, "VERIFY_RESULT": "failure"}, 1, ["필수 검사 결과: failure"]),
    "workflow-gate-narrow-b-split": ({**GATE_OK, "SHARD_B": "b", "SHARD_B_RESULT": "success"}, 1, ["범위 판정이 다릅니다"]),
    "workflow-gate-narrow-merged": ({**GATE_OK, "MERGED_A": "1,2"}, 1, ["나누지 않은 실행에서 커버리지를 합쳤습니다"]),
    "workflow-gate-split": (GATE_SPLIT, 0, ["비교 기준 일치: 111111111111", "커버리지 합침: 러너 b(프로파일 101,201)", "통과"]),
    "workflow-gate-split-merged-a": ({**GATE_SPLIT, "MERGED_A": "101,201", "MERGED_B": ""}, 0, ["커버리지 합침: 러너 a("]),
    "workflow-gate-split-merged-both": ({**GATE_SPLIT, "MERGED_A": "101,201"}, 0, ["커버리지 합침: 러너 a·b("]),
    "workflow-gate-split-no-base": ({**GATE_SPLIT, "PLAN_BASE": "", "VERIFY_BASE": "", "SHARD_B_BASE": ""}, 0,
                                    ["비교 기준 일치: 없음", "통과"]),
    "workflow-gate-split-plan-failure": ({**GATE_SPLIT, "PLAN_RESULT": "failure"}, 1, ["넓힘 판정(plan) 결과: failure"]),
    "workflow-gate-split-plan-skipped": ({**GATE_SPLIT, "PLAN_RESULT": "skipped"}, 1, ["넓힘 판정(plan) 결과: skipped"]),
    "workflow-gate-split-base-moved": ({**GATE_SPLIT, "VERIFY_BASE": "2" * 40}, 1, ["비교 기준", "222222222222", "111111111111"]),
    "workflow-gate-split-b-base-moved": ({**GATE_SPLIT, "SHARD_B_BASE": "2" * 40}, 1, ["비교 기준", "222222222222"]),
    "workflow-gate-split-a-no-base": ({**GATE_SPLIT, "VERIFY_BASE": ""}, 1, ["비교 기준", "없음"]),
    "workflow-gate-split-b-failure": ({**GATE_SPLIT, "SHARD_B_RESULT": "failure"}, 1, ["러너 b"]),
    "workflow-gate-split-b-narrow": ({**GATE_SPLIT, "SHARD_B": ""}, 1, ["러너 b"]),
    # 아무도 합치지 않음: 두 러너 모두 성공했어도 커버리지 목표를 보지 않았으면 실패
    "workflow-gate-split-none-merged": ({**GATE_SPLIT, "MERGED_B": ""}, 1, ["합쳐 판정한 러너가 없습니다"]),
    # 러너 b만 다시 돈 시도에서 러너 a의 merged는 앞 시도 값(101,200)이다. 이번 쌍(101,201)이 아니면 세지 않는다
    "workflow-gate-split-stale-merge": ({**GATE_SPLIT, "MERGED_A": "101,200", "MERGED_B": ""}, 1, ["합쳐 판정한 러너가 없습니다"]),
    "workflow-gate-split-no-profile-id": ({**GATE_SPLIT, "PROFILE_B": ""}, 1, ["artifact ID를 넘겨받지 못했습니다"]),
}


def check_gate(case, env, expected, words):
    with tempfile.TemporaryDirectory(prefix="djc-workflow-gate-") as directory:
        result, _ = run_workflow_step("name: 모든 필수 검사 성공 확인", env, directory)
        text = result.stdout + result.stderr
        assert result.returncode == expected, f"종료코드 {result.returncode}, 기대값 {expected}\n{text}"
        for word in words:
            assert word in text, f"출력에 {word!r} 없음\n{text}"


# 비교 기준 단계(- &base-step): 러너 b(FROM_PLAN=true)는 plan이 구한 기준을 그대로 쓰고 scripts/ci-base.sh를 다시 부르지 않는다.
# 러너 a·plan은 지금처럼 ci-base.sh로 구한다. (환경, 종료코드, 기대 기준 이름(A·B·빈 값), ci-base.sh를 불렀는지, 출력에 있어야 할 말)
BASE_STEP_CASES = {
    "workflow-base-own": ({}, 0, "B", True, []),
    "workflow-base-from-plan": ({"FROM_PLAN": "true", "PLANNED_BASE": "A", "PLANNED_REASON": ""}, 0, "A", False,
                                ["plan이 구한 비교 기준"]),
    "workflow-base-from-plan-none": ({"FROM_PLAN": "true", "PLANNED_BASE": "", "PLANNED_REASON": "새 브랜치라 앞 끝이 없습니다"},
                                     0, "", False, ["새 브랜치라 앞 끝이 없습니다", "전체 검사로 넓힙니다"]),
    "workflow-base-from-plan-missing": ({"FROM_PLAN": "true", "PLANNED_BASE": "1234567890abcdef1234567890abcdef12345678",
                                         "PLANNED_REASON": ""}, 1, None, False, ["받은 기록에 없습니다"]),
    "workflow-base-from-plan-empty": ({"FROM_PLAN": "true", "PLANNED_BASE": "", "PLANNED_REASON": ""}, 1, None, False,
                                      ["plan의 비교 기준을 받지 못했습니다"]),
}


def check_base_step(case, env, expected, want, own, words):
    with tempfile.TemporaryDirectory(prefix="djc-workflow-base-") as directory:
        root = Path(directory)
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]

        def run(*arguments):
            return subprocess.run(git + list(arguments), cwd=root, check=True, capture_output=True, text=True).stdout.strip()

        run("init", "-q", "-b", "dev")
        shas = {}
        for name in ("A", "B"):
            (root / f"{name}.txt").write_text(name)
            run("add", "-A")
            run("commit", "-qm", name)
            shas[name] = run("rev-parse", "HEAD")
        (root / "scripts").mkdir()
        # 가짜 ci-base.sh: 부르면 표시를 남기고 B를 기준으로 낸다(plan 뒤 대상 브랜치가 움직여 기준이 달라진 경우)
        (root / "scripts/ci-base.sh").write_text(f"#!/bin/bash\ntouch ci-base-called\nprintf 'base=%s\\nreason=\\n' {shas['B']}\n")
        (root / "scripts/ci-base.sh").chmod(0o755)
        (root / "scripts/affected-tests.py").write_text('print(\'{"scope": "full"}\')\n')
        values = {key: shas.get(value, value) for key, value in env.items()}
        result, fields = run_workflow_step("- &base-step", {"EVENT": "pull_request", "BASE_REF": "dev", **values}, root)
        text = result.stdout + result.stderr
        assert result.returncode == expected, f"종료코드 {result.returncode}, 기대값 {expected}\n{text}"
        assert (root / "ci-base-called").exists() == own, f"ci-base.sh 호출 {not own}, 기대값 {own}\n{text}"
        if want is not None:
            assert fields.get("base") == shas.get(want, ""), f"기준 {fields.get('base')!r}, 기대값 {shas.get(want, '')!r}\n{text}"
            assert fields.get("scope") == "full", f"범위 {fields.get('scope')!r}\n{text}"
        for word in words:
            assert word in text, f"출력에 {word!r} 없음\n{text}"


# 도구 체인 대조(리뷰 지적 5): 러너마다 프로파일 옆에 캐시 키의 도구 체인 지문을 남기고(- &shard-toolchain-step),
# 합치는 러너는 러너 a·b의 기록과 자기 지문이 모두 같아야 합친다. (러너 a 지문, 러너 b 지문, 합치는 러너 지문, 종료코드, 출력에 있어야 할 말)
TOOLCHAIN_CASES = {
    "workflow-toolchain-same": ("k1", "k1", "k1", 0, ["도구 체인 일치: 러너 a·b k1"]),
    "workflow-toolchain-shards-differ": ("k1", "k2", "k1", 1, ["러너 a와 b의 도구 체인", "k2"]),
    "workflow-toolchain-merge-differs": ("k1", "k1", "k3", 1, ["합치는 러너의 도구 체인", "k3"]),
    "workflow-toolchain-missing-b": ("k1", None, "k1", 1, ["coverage-shard-b.toolchain", "0개"]),
    "workflow-toolchain-empty-a": ("", "k1", "k1", 1, ["러너 a의 도구 체인 기록이 비었습니다"]),
}


def check_toolchain(case, key_a, key_b, merge_key, expected, words):
    with tempfile.TemporaryDirectory(prefix="djc-workflow-toolchain-") as directory:
        root = Path(directory)
        shards = root / "coverage-shards"
        for shard, key in (("a", key_a), ("b", key_b)):
            if key is None:
                continue
            # 러너의 기록 단계를 그대로 돌려 남긴 파일을, 자기 것(own)·받은 것(partner) 폴더에 둔 모양처럼 옮긴다
            logs = root / f"logs-{shard}"
            result, _ = run_workflow_step("- &shard-toolchain-step",
                                          {"SHARD": shard, "TOOLCHAIN_KEY": key, "DJC_CHECK_LOG_ROOT": str(logs)}, root)
            assert result.returncode == 0, f"러너 {shard} 기록 단계 종료코드 {result.returncode}\n{result.stdout}{result.stderr}"
            written = list(logs.rglob("*.toolchain"))
            assert [path.name for path in written] == [f"coverage-shard-{shard}.toolchain"], f"기록 파일: {written}"
            target = shards / ("own" if shard == "a" else "partner/coverage-shard-b-9-1")
            target.mkdir(parents=True)
            written[0].rename(target / written[0].name)
        shards.mkdir(exist_ok=True)
        result, _ = run_workflow_step("- &toolchain-compare-step", {"MERGE_TOOLCHAIN": merge_key}, root)
        text = result.stdout + result.stderr
        assert result.returncode == expected, f"종료코드 {result.returncode}, 기대값 {expected}\n{text}"
        for word in words:
            assert word in text, f"출력에 {word!r} 없음\n{text}"


# 러너 안 커버리지 합치기(#426): 각 러너는 자기 프로파일을 올린 뒤 상대 러너의 프로파일을 찾고(- &partner-step), 있으면 합친다
# (- &merge-step). 가짜 curl이 GitHub REST API(실행의 산출물, 시도의 시작 시각·job)를 흉내 낸다. 마지막에 집계 job을 돌려 판정을 본다.
# 산출물·job 목록은 {"seq": [첫 조회, 둘째 조회, …]}로 주면 조회마다 바뀐다(마지막 값이 이어진다). 산출물은 100개씩 나눠 준다.
FAKE_CURL = r"""#!/usr/bin/env python3
import json, os, re, sys
from pathlib import Path
api = Path(os.environ["FAKE_API"])
token = sys.stdin.read()
url = sys.argv[-1]
with open(api / "calls.txt", "a") as calls:
    calls.write(f"{url}\t{'Bearer' in token}\t{'Bearer' in ' '.join(sys.argv)}\n")
if (api / "fail").exists():
    sys.exit(22)
path, _, query = url.partition("?")
fields = dict(part.split("=") for part in query.split("&") if part)
page, per_page = int(fields.get("page", "1")), int(fields.get("per_page", "30"))


def current(kind):
    data = json.loads((api / f"{kind}.json").read_text())
    if not (isinstance(data, dict) and "seq" in data):
        return data
    counter = api / f"{kind}-calls.txt"
    count = int(counter.read_text()) if counter.exists() else 0
    if page == 1:
        count += 1
        counter.write_text(str(count))
    return data["seq"][min(count, len(data["seq"])) - 1]


if path.endswith("/artifacts"):
    print(json.dumps({"artifacts": current("artifacts")[(page - 1) * per_page:page * per_page]}))
elif re.search(r"/attempts/[0-9]+/jobs$", path):
    print(json.dumps({"jobs": current("jobs")[(page - 1) * per_page:page * per_page]}))
elif match := re.search(r"/attempts/([0-9]+)$", path):
    started = json.loads((api / "attempts.json").read_text())
    print(json.dumps({"run_attempt": int(match[1]), "run_started_at": started[match[1]]}))
else:
    sys.exit(22)
"""
JOB_NAMES = {"a": "검사 (changed)", "b": "검사 (changed, 러너 b) (changed)"}
PARTNER_JOB = {"a": "검사 (changed, 러너 b)", "b": "검사 (changed)"}
STARTED = {1: "2026-12-01T08:00:00Z", 2: "2026-12-01T09:00:00Z", 3: "2026-12-01T10:00:00Z"}
# 기다림·다시 조회는 시험에서 잠들지 않고 횟수만 줄인다
WAIT_ENV = {"PARTNER_POLL_SECONDS": "0", "PARTNER_WAIT_POLLS": "3", "PARTNER_MISSING_POLLS": "3"}


def artifact_id(shard, attempt):
    return str((100 if shard == "a" else 200) + attempt)


def run_shard(root, shard, attempt, uploaded, partner_job, fail_api=False, fail_merge=False, filler=0):
    """러너 하나의 '상대 러너 프로파일 찾기'와 (찾았으면) '커버리지 합치기' 단계를 돌린다. (결과 텍스트, 종료코드, merged, API 호출)"""
    work = root / f"runner-{shard}-{attempt}"
    api = work / "api"
    logs = work / "logs"
    (work / "bin").mkdir(parents=True)
    (work / "scripts").mkdir()
    api.mkdir()
    (logs / "run.1").mkdir(parents=True)
    (logs / "run.1" / f"coverage-shard-{shard}.profdata").write_text(f"profile {shard}")
    (logs / f"coverage-shard-{shard}.toolchain").write_text("k1\n")
    curl = work / "bin/curl"
    curl.write_text(FAKE_CURL)
    curl.chmod(0o755)
    # 가짜 check.sh: 합친 폴더를 기록하고 통과한다(fail_merge면 목표 미달처럼 실패한다)
    check = work / "scripts/check.sh"
    check.write_text("#!/bin/bash\necho \"$@\" > merge-called\nfind \"$2\" -type f | sort >> merge-called\necho '── 검사 요약 ──'\n"
                     + ("echo '✘ 커버리지 목표 미달'\nexit 1\n" if fail_merge else ""))
    check.chmod(0o755)
    if fail_api:
        (api / "fail").touch()
    run_id = "9"

    def artifacts(parts):
        listed = [{"id": 5000 + number, "name": f"check-logs-changed-{run_id}-{number}", "expired": False}
                  for number in range(filler)]
        listed += [{"id": int(artifact_id(part, number)), "name": f"coverage-shard-{part}-{run_id}-{number}", "expired": False}
                   for part, number in parts]
        return listed

    partner = "b" if shard == "a" else "a"

    def jobs(state):
        status, conclusion, completed, started = state
        return [{"name": "넓힘 판정(러너 b) (changed)", "status": "completed", "conclusion": "success",
                 "started_at": STARTED[1], "completed_at": STARTED[1]},
                {"name": JOB_NAMES[shard], "status": "in_progress", "conclusion": None,
                 "started_at": STARTED[attempt], "completed_at": None},
                {"name": JOB_NAMES[partner], "status": status, "conclusion": conclusion,
                 "started_at": started, "completed_at": completed},
                {"name": "빌드·테스트·커버리지", "status": "queued", "conclusion": None, "started_at": None, "completed_at": None}]

    sequence = isinstance(uploaded, dict)
    (api / "artifacts.json").write_text(json.dumps(
        {"seq": [artifacts(parts) for parts in uploaded["seq"]]} if sequence else artifacts(uploaded)))
    sequence = isinstance(partner_job, dict)
    (api / "jobs.json").write_text(json.dumps(
        {"seq": [jobs(state) for state in partner_job["seq"]]} if sequence else jobs(partner_job)))
    (api / "attempts.json").write_text(json.dumps({str(number): STARTED[number] for number in STARTED}))
    env = {"SHARD": shard, "PARTNER_JOB": PARTNER_JOB[shard], "GH_TOKEN": "secret-token", "GITHUB_RUN_ID": run_id,
           "GITHUB_RUN_ATTEMPT": str(attempt), "GITHUB_API_URL": "https://api.test", "GITHUB_REPOSITORY": "o/r",
           "DJC_CHECK_LOG_ROOT": str(logs), "FAKE_API": str(api), "PATH": f"{work / 'bin'}:{os.environ['PATH']}",
           **WAIT_ENV}
    result, fields = run_workflow_step("- &partner-step", env, work)
    text = result.stdout + result.stderr
    calls = (api / "calls.txt").read_text() if (api / "calls.txt").exists() else ""
    assert "\tFalse\t" not in calls, f"토큰 없이 API를 부름\n{calls}"
    assert "\tTrue\n" not in calls, f"토큰을 명령줄에 둠\n{calls}"
    if result.returncode != 0 or not fields.get("partner-artifact"):
        assert not (work / "coverage-shards").exists() or result.returncode != 0, f"합치지 않는데 프로파일을 모음\n{text}"
        return text, result.returncode, "", calls
    own = sorted(path.name for path in (work / "coverage-shards/own").iterdir())
    assert own == [f"coverage-shard-{shard}.profdata", f"coverage-shard-{shard}.toolchain"], f"모은 자기 파일: {own}"
    merge, merge_fields = run_workflow_step("- &merge-step", {
        "SHARD": shard, "OWN_PROFILE": artifact_id(shard, attempt), "PARTNER_PROFILE": fields["partner-artifact"],
        "PARTNER_ATTEMPT": fields["partner-attempt"], "GITHUB_RUN_ATTEMPT": str(attempt)}, work)
    text += merge.stdout + merge.stderr
    called = (work / "merge-called").read_text()
    assert called.startswith(f"--merge-coverage {work / 'coverage-shards'}"), f"check.sh 인자: {called}"
    if fail_merge:
        # 합치기가 실패하면 그 단계가 실패하고 merged를 내지 않는다(집계 job이 이 러너를 세지 않는다)
        assert merge.returncode != 0, f"합치기 실패에도 단계가 통과함\n{text}"
        assert "merged" not in merge_fields, f"합치기 실패에도 merged를 냄: {merge_fields}\n{text}"
        assert "커버리지 합침:" not in text, f"합치기 실패에도 합침 줄을 남김\n{text}"
        return text, merge.returncode, "", calls
    assert merge.returncode == 0, f"합치기 단계 종료코드 {merge.returncode}\n{text}"
    return text, 0, merge_fields.get("merged", ""), calls


IN_PROGRESS = ("in_progress", None, None, None)


def at(attempt, second):
    return STARTED[attempt].replace(":00Z", f":{second:02d}Z")


def done(attempt, conclusion="success"):
    """이번 시도가 시작된 뒤 끝난 job(같은 시도)."""
    return ("completed", conclusion, at(attempt, 30), at(attempt, 5))


def copied(attempt, conclusion="success", origin=None):
    """앞 시도(origin, 기본은 바로 앞) 결과를 그대로 쓰는 job: 그 시도에 시작해 이번 시도가 시작되기 전에 끝났다."""
    origin = origin or attempt - 1
    return ("completed", conclusion, at(origin, 30), at(origin, 5))


# 경우: 러너 차례 [(러너, 시도, 그때 올라가 있는 산출물, 상대 job[, 옵션])], 기대 (러너별 merged·종료코드·출력 말), 집계 job 입력.
MERGE_FLOW_CASES = {
    # 나중에 끝난 러너(b)만 합친다. 먼저 끝난 a는 b가 끝나기를 기다리다 상한을 넘겨 합치지 않는다
    "workflow-merge-later-runner": (
        [("a", 1, [("a", 1)], IN_PROGRESS), ("b", 1, [("a", 1), ("b", 1)], done(1))],
        {"a": ("", 0, ["러너 b가 이번 시도에서 아직 돌고 있습니다(in_progress/-)", "기다림 상한", "러너 b가 끝나며 합칩니다"]),
         "b": ("101,201", 0, ["합칠 상대 프로파일: 러너 a 101(시도 1)", "커버리지 합침: 러너 b가"])},
        {"PROFILE_A": "101", "PROFILE_B": "201"}, 0, ["커버리지 합침: 러너 b(프로파일 101,201)"]),
    # 동시에 끝남: 두 러너 모두 상대 것을 보고 합친다. 결과는 같다
    "workflow-merge-simultaneous": (
        [("a", 1, [("a", 1), ("b", 1)], IN_PROGRESS), ("b", 1, [("a", 1), ("b", 1)], IN_PROGRESS)],
        {"a": ("101,201", 0, ["러너 b의 이번 시도 프로파일이 있습니다"]), "b": ("101,201", 0, ["러너 a의 이번 시도 프로파일이 있습니다"])},
        {"PROFILE_A": "101", "PROFILE_B": "201"}, 0, ["커버리지 합침: 러너 a·b"]),
    # 경쟁: 먼저 찾은 a는 b의 프로파일을 못 봤지만 job 목록을 볼 때는 b가 이미 끝났다. 다시 조회해도 안 보이면 b가 합친다
    "workflow-merge-race": (
        [("a", 2, [("a", 1), ("b", 1), ("a", 2)], done(2)), ("b", 2, [("a", 1), ("b", 1), ("a", 2), ("b", 2)], done(2))],
        {"a": ("", 0, ["러너 b가 이번 시도에서 끝났지만(completed/success)", "3번 다시 찾아도"]),
         "b": ("102,202", 0, ["러너 a의 이번 시도 프로파일이 있습니다"])},
        {"PROFILE_A": "102", "PROFILE_B": "202"}, 0, ["커버리지 합침: 러너 b(프로파일 102,202)"]),
    # 돌고 있던 상대를 기다린다: a가 찾을 때 b는 아직 돌았고, 기다리는 사이 b가 올리고 끝났다. a가 합친다
    "workflow-merge-wait-partner": (
        [("a", 1, {"seq": [[("a", 1)], [("a", 1)], [("a", 1), ("b", 1)]]}, {"seq": [IN_PROGRESS, done(1)]})],
        {"a": ("101,201", 0, ["러너 b가 이번 시도에서 아직 돌고 있습니다(in_progress/-). 끝나기를", "합칠 상대 프로파일: 러너 b 201(시도 1)"])},
        {"PROFILE_A": "101", "PROFILE_B": "201"}, 0, ["커버리지 합침: 러너 a(프로파일 101,201)"]),
    # 업로드 뒤 첫 조회 누락: 두 러너 모두 첫 조회에서 상대 산출물을 못 봤다(상대는 이미 성공으로 끝남). 다시 조회해 합친다
    "workflow-merge-listing-lag": (
        [("a", 1, {"seq": [[("a", 1)], [("a", 1), ("b", 1)]]}, done(1)),
         ("b", 1, {"seq": [[("b", 1)], [("a", 1), ("b", 1)]]}, done(1))],
        {"a": ("101,201", 0, ["러너 b의 이번 시도 프로파일이 있습니다"]), "b": ("101,201", 0, ["러너 a의 이번 시도 프로파일이 있습니다"])},
        {"PROFILE_A": "101", "PROFILE_B": "201"}, 0, ["커버리지 합침: 러너 a·b"]),
    # 산출물이 100개를 넘어 상대 프로파일이 둘째 쪽에 있다
    "workflow-merge-second-page": (
        [("b", 1, [("a", 1), ("b", 1)], done(1), {"filler": 150})],
        {"b": ("101,201", 0, ["러너 a의 이번 시도 프로파일이 있습니다"])},
        {"PROFILE_A": "101", "PROFILE_B": "201"}, 0, ["커버리지 합침: 러너 b(프로파일 101,201)"]),
    # 상대 산출물 없음: 상대가 이번 시도에서 실패해 올리지 않았다. 아무도 합치지 않아 집계 job이 실패한다
    "workflow-merge-no-partner": (
        [("a", 1, [("a", 1)], done(1, "failure"))],
        {"a": ("", 0, ["러너 b가 이번 시도에서 프로파일 없이 끝났습니다(completed/failure)"])},
        {"PROFILE_A": "101", "PROFILE_B": "", "SHARD_B_RESULT": "failure"}, 1, ["러너 b"]),
    # 합치기(check.sh --merge-coverage)가 실패하면 그 러너는 merged를 내지 않는다. 아무도 합치지 않아 집계 job이 실패한다
    "workflow-merge-merge-fails": (
        [("a", 1, [("a", 1)], IN_PROGRESS), ("b", 1, [("a", 1), ("b", 1)], done(1), {"fail_merge": True})],
        {"a": ("", 0, ["기다림 상한"]), "b": ("", 1, ["커버리지 목표 미달"])},
        {"PROFILE_A": "101", "PROFILE_B": "201", "SHARD_B_RESULT": "failure"}, 1, ["러너 b"]),
    # 모든 job 다시 실행(시도 2): 상대의 앞 시도(1) 프로파일이 있어도 섞지 않는다. 이번 시도 것만 쓴다
    "workflow-merge-full-rerun": (
        [("a", 2, [("a", 1), ("b", 1), ("a", 2)], IN_PROGRESS), ("b", 2, [("a", 1), ("b", 1), ("a", 2), ("b", 2)], done(2))],
        {"a": ("", 0, ["아직 돌고 있습니다"]), "b": ("102,202", 0, ["합칠 상대 프로파일: 러너 a 102(시도 2)"])},
        {"PROFILE_A": "102", "PROFILE_B": "202", "MERGED_A": ""}, 0, ["커버리지 합침: 러너 b(프로파일 102,202)"]),
    # 러너 b만 다시 실행(시도 2): 러너 a는 시도 1 결과를 그대로 쓴다. b가 a의 시도 1 프로파일로 합친다.
    # a의 merged 출력은 앞 시도 값(101,201)이라 집계 job이 세지 않는다
    "workflow-merge-rerun-b": (
        [("b", 2, [("a", 1), ("b", 1), ("b", 2)], copied(2))],
        {"b": ("101,202", 0, ["러너 a는 시도 1의 결과를 그대로 씁니다(부분 재실행)"])},
        {"PROFILE_A": "101", "PROFILE_B": "202", "MERGED_A": "101,201"}, 0, ["커버리지 합침: 러너 b(프로파일 101,202)"]),
    # 러너 a만 다시 실행(시도 3): 러너 b는 시도 2 결과를 그대로 쓴다(그 job이 시작한 시도의 프로파일)
    "workflow-merge-rerun-a": (
        [("a", 3, [("a", 1), ("b", 1), ("b", 2), ("a", 3)], copied(3))],
        {"a": ("103,202", 0, ["러너 b는 시도 2의 결과를 그대로 씁니다(부분 재실행)"])},
        {"PROFILE_A": "103", "PROFILE_B": "202", "MERGED_B": "101,202"}, 0, ["커버리지 합침: 러너 a(프로파일 103,202)"]),
    # 러너 b가 시도 1에서 끝난 결과를 시도 2·3에서 그대로 쓴다: 시도 1 프로파일을 고른다(남은 것 가운데 나중 것이 아님)
    "workflow-merge-rerun-a-origin": (
        [("a", 3, [("a", 1), ("b", 1), ("a", 2), ("a", 3)], copied(3, origin=1))],
        {"a": ("103,201", 0, ["러너 b는 시도 1의 결과를 그대로 씁니다(부분 재실행)"])},
        {"PROFILE_A": "103", "PROFILE_B": "201"}, 0, ["커버리지 합침: 러너 a(프로파일 103,201)"]),
    # 러너 b가 시도 1·2에서 성공했고 시도 2 프로파일만 사라진 뒤 a만 다시 돈다(시도 3). GitHub는 b의 시도 2 출력을 쓰므로
    # 시도 1 프로파일로 합치면 안 된다. 합치기 전에 실패한다
    "workflow-merge-rerun-a-origin-lost": (
        [("a", 3, [("a", 1), ("b", 1), ("a", 3)], copied(3))],
        {"a": ("", 1, ["러너 b는 시도 2의 결과를 그대로 쓰는데", "모든 job을 다시 실행하세요"])}, None, None, []),
    # 앞 시도 결과를 그대로 쓰는 상대의 프로파일이 사라짐(보존 1일): 이 러너가 실패한다
    "workflow-merge-copied-expired": (
        [("b", 2, [("b", 1), ("b", 2)], copied(2))],
        {"b": ("", 1, ["보존 기간(1일)이 지났거나", "모든 job을 다시 실행하세요"])}, None, None, []),
    # 앞 시도에서 실패한 그대로인 상대: 합치지 않는다(집계 job이 그 실패로 막는다)
    "workflow-merge-copied-failed": (
        [("b", 2, [("a", 1), ("b", 2)], copied(2, "failure"))],
        {"b": ("", 0, ["앞 시도 결과(completed/failure)를 그대로 쓰는 job이라 합치지 않습니다"])}, None, None, []),
}


def check_merge_flow(case, turns, expected, gate, gate_code, gate_words):
    with tempfile.TemporaryDirectory(prefix="djc-workflow-merge-") as directory:
        root = Path(directory)
        merged = {}
        for shard, attempt, uploaded, partner_job, *options in turns:
            text, code, value, calls = run_shard(root, shard, attempt, uploaded, partner_job, **(options[0] if options else {}))
            want, want_code, words = expected[shard]
            assert code == want_code, f"러너 {shard} 종료코드 {code}, 기대값 {want_code}\n{text}"
            assert value == want, f"러너 {shard} merged {value!r}, 기대값 {want!r}\n{text}"
            for word in words:
                assert word in text, f"러너 {shard} 출력에 {word!r} 없음\n{text}"
            if case == "workflow-merge-later-runner" and shard == "a":
                # 상한(3번)까지 상대 job을 다시 본 뒤 끝낸다
                jobs = calls.count("/jobs?")
                assert jobs == 4, f"돌고 있는 상대 job을 {jobs}번 봄(기대 4번)\n{calls}"
            if case == "workflow-merge-second-page":
                assert "/artifacts?per_page=100&page=2" in calls, f"둘째 쪽을 보지 않음\n{calls}"
            merged[shard] = value
        if gate is None:
            return
        env = {**GATE_SPLIT, "MERGED_A": merged.get("a", ""), "MERGED_B": merged.get("b", ""), **gate}
        result, _ = run_workflow_step("name: 모든 필수 검사 성공 확인", env, root)
        text = result.stdout + result.stderr
        assert result.returncode == gate_code, f"집계 종료코드 {result.returncode}, 기대값 {gate_code}\n{text}"
        for word in gate_words:
            assert word in text, f"집계 출력에 {word!r} 없음\n{text}"


def check_merge_api_error():
    with tempfile.TemporaryDirectory(prefix="djc-workflow-merge-") as directory:
        text, code, value, _ = run_shard(Path(directory), "a", 1, [("a", 1), ("b", 1)], IN_PROGRESS, fail_api=True)
        assert code == 1 and not value, f"API 실패에 종료코드 {code}, merged {value!r}\n{text}"
        assert "호출이 실패했습니다" in text and "secret-token" not in text, text


# job 사이 연결: (job, 있어야 할 글자, 없어야 할 글자)
WORKFLOW_WIRING = {
    # 러너 a는 아무것도 기다리지 않고, 실제로 쓴 기준·올린 프로파일 ID·합친 쌍을 출력한다. 번들은 넘기지 않는다
    "verify": (["base: ${{ steps.base.outputs.base }}", "profile-artifact: ${{ steps.shard-profile.outputs.artifact-id }}",
                "run-attempt: ${{ github.run_attempt }}", "merged: ${{ steps.merge.outputs.merged }}",
                "permissions: &shard-permissions", "actions: read", "- &shard-toolchain-step", "- &partner-step",
                "- &partner-download-step", "- &toolchain-compare-step", "- &merge-step",
                "PARTNER_JOB: ${{ env.WIDE_SHARD == 'a' && '검사 (changed, 러너 b)' || '검사 (changed)' }}"],
               ["needs:", "bundles-artifact", "coverage-bundles-"]),
    "plan": (["base: ${{ steps.base.outputs.base }}", "reason: ${{ steps.base.outputs.reason }}"], ["actions: read"]),
    # 러너 b는 plan의 기준을 받아 쓰고, 러너 a와 같은 찾기·합치기 단계를 돈다
    "verify-b": (["needs: plan", "FROM_PLAN: 'true'", "PLANNED_BASE: ${{ needs.plan.outputs.base }}",
                  "PLANNED_REASON: ${{ needs.plan.outputs.reason }}", "base: ${{ steps.base.outputs.base }}",
                  "profile-artifact: ${{ steps.shard-profile.outputs.artifact-id }}", "run-attempt: ${{ github.run_attempt }}",
                  "merged: ${{ steps.merge.outputs.merged }}", "permissions: *shard-permissions",
                  "- *shard-toolchain-step", "- *shard-coverage-step", "- *partner-step", "- *partner-download-step",
                  "- *toolchain-compare-step", "- *merge-step"], []),
    # 집계 job은 별도 합치기 job을 기다리지 않고 러너가 낸 프로파일 ID·합친 쌍으로 판정한다. 권한을 더하지 않는다
    "check": (["needs: [plan, verify, verify-b]", "PLAN_BASE: ${{ needs.plan.outputs.base }}",
               "VERIFY_BASE: ${{ needs.verify.outputs.base }}", "SHARD_B_BASE: ${{ needs.verify-b.outputs.base }}",
               "PROFILE_A: ${{ needs.verify.outputs.profile-artifact }}", "PROFILE_B: ${{ needs.verify-b.outputs.profile-artifact }}",
               "MERGED_A: ${{ needs.verify.outputs.merged }}", "MERGED_B: ${{ needs.verify-b.outputs.merged }}"],
              ["coverage-merge", "actions: read"]),
}


def check_workflow_wiring():
    text = WORKFLOW.read_text(encoding="utf-8")
    # 넓힌 실행의 macOS job은 러너 a·b 둘뿐이다(별도 합치기 job 없음)
    assert "\n  coverage-merge:" not in text, "별도 coverage-merge job이 남아 있음"
    assert text.count("runs-on: xcode-27") == 2, f"xcode-27 job이 {text.count('runs-on: xcode-27')}개"
    for job, (present, absent) in WORKFLOW_WIRING.items():
        body = workflow_job(job)
        for word in present:
            assert word in body, f"{job} job에 {word!r} 없음"
        for word in absent:
            assert word not in body, f"{job} job에 {word!r} 있음"
    # 프로파일 artifact는 도구 체인 기록도 함께 넘기고, 이름의 시도 번호로 상대가 이번 시도 것을 고른다
    step = text.split("- &shard-coverage-step", 1)[1].split("\n      - ", 1)[0]
    assert "coverage-shard-*.toolchain" in step, "러너 프로파일 artifact에 도구 체인 기록이 없음"
    assert "name: coverage-shard-${{ steps.check.outputs.shard }}-${{ github.run_id }}-${{ github.run_attempt }}" in step
    # 좁힌 실행·릴리스 검사(러너 몫 없음)는 프로파일을 올리지 않으므로 상대를 찾지도 합치지도 않는다
    assert "if: steps.check.outcome == 'success' && steps.check.outputs.shard != ''" in step, "프로파일 넘기기 조건이 바뀜"
    for marker, condition in (("- &partner-step", "if: steps.shard-profile.outputs.artifact-id != ''"),
                              ("- &partner-download-step", "if: steps.partner.outputs.partner-artifact != ''"),
                              ("- &toolchain-compare-step", "if: steps.partner.outputs.partner-artifact != ''"),
                              ("- &merge-step", "if: steps.partner.outputs.partner-artifact != ''")):
        part = text.split(marker, 1)[1].split("\n      - ", 1)[0]
        assert condition in part, f"{marker} 조건 {condition!r} 없음"
    # 합치기는 자기 프로파일을 올린 뒤에 찾는다(올리기가 찾기보다 먼저여야 함께 끝나도 하나는 상대 것을 본다)
    order = [text.index(marker) for marker in ("- &shard-coverage-step", "- &partner-step", "- &partner-download-step",
                                                "- &toolchain-compare-step", "- &merge-step")]
    assert order == sorted(order), "프로파일 올리기·찾기·받기·대조·합치기 순서가 바뀜"
    download = text.split("- &partner-download-step", 1)[1].split("\n      - ", 1)[0]
    for word in ("artifact-ids: ${{ steps.partner.outputs.partner-artifact }}", "github-token: ${{ github.token }}",
                 "run-id: ${{ github.run_id }}"):
        assert word in download, f"상대 프로파일 받기에 {word!r} 없음"


# 제한 시간(리뷰 재리뷰 3 지적 2): 나중에 끝난 러너가 시험을 마친 뒤에도 찾기·받기·대조·합치기와 뒤처리(캐시 저장·요약·로그)를
# 끝낼 여유가 job 제한 안에 있어야 한다. 단계 제한의 합 + 뒤처리 10분 ≤ job 제한(넓힌 changed 러너 a·b). 릴리스 job 제한은 그대로다.
TIMED_STEPS = ("- &check-step", "name: 검사 스크립트 회귀", "- &partner-step", "- &partner-download-step",
               "- &toolchain-compare-step", "- &merge-step")


def check_workflow_timeouts():
    text = WORKFLOW.read_text(encoding="utf-8")
    total = 0
    for marker in TIMED_STEPS:
        part = text.split(marker, 1)[1].split("\n      - ", 1)[0]
        found = re.search(r"\n        timeout-minutes: ([0-9]+)\n", part)
        assert found, f"{marker} 단계에 timeout-minutes가 없음"
        total += int(found[1])
    need = total + 10
    verify = workflow_job("verify")
    assert "timeout-minutes: ${{ matrix.mode == 'changed' && " in verify, "러너 a job 제한이 changed와 릴리스를 나누지 않음"
    changed, release = map(int, re.search(r"timeout-minutes: \$\{\{ matrix\.mode == 'changed' && ([0-9]+) \|\| ([0-9]+) \}\}",
                                          verify).groups())
    assert release == 55, f"릴리스 job 제한이 {release}분으로 바뀜(55분이어야 함)"
    shard_b = int(re.search(r"\n    timeout-minutes: ([0-9]+)\n", workflow_job("verify-b"))[1])
    for job, minutes in (("verify(changed)", changed), ("verify-b", shard_b)):
        assert minutes >= need, f"{job} job 제한 {minutes}분 < 단계 제한 합 {total}분 + 뒤처리 10분"


# 인자로 경우 이름의 일부를 주면 그것만 돈다(예: scripts/test-check.py affected changed). 인자가 없으면 전부.
ONLY = sys.argv[1:]


def selected(name):
    return not ONLY or any(part in name for part in ONLY)


def attempt(name, check, *arguments):
    try:
        check(*arguments)
        print(f"✔ {name}")
        return 0
    except (AssertionError, OSError, UnicodeError, ValueError, KeyError, re.error, StopIteration,
            subprocess.SubprocessError) as error:
        print(f"✘ {name}: {error}")
        return 1


runs = []
runs += [(case, check_affected, (case, *arguments)) for case, arguments in AFFECTED_CASES.items()]
runs += [(case, check_affected_extra, (case,)) for case in AFFECTED_EXTRA]
runs += [(case, check_optin_plan, (case,)) for case in OPTIN_PLAN_CASES]
runs += [(case, check_optin_hint, (case, *arguments)) for case, arguments in OPTIN_HINT_CASES.items()]
runs += [(case, check_optin_drift, (case, *arguments)) for case, arguments in OPTIN_DRIFT_CASES.items()]
runs += [("optin-real", check_optin_real, ("optin-real",))]
runs += [(case, check_ui_diff, (case, *arguments)) for case, arguments in UI_DIFF_CASES.items()]
runs += [("affected-real-map", check_real_map, ())]
runs += [(case, check_real_safety, (case, *arguments)) for case, arguments in REAL_SAFETY_CASES.items()]
runs += [(case, check_write_requirements, arguments) for case, arguments in WRITE_REQUIREMENT_CASES.items()]
runs += [(case, check_reuse, (case,)) for case in REUSE_CASES]
runs += [(case, check_usb_release, arguments) for case, arguments in USB_RELEASE_CASES.items()]
runs += [(case, check_changed, (case, *arguments)) for case, arguments in CHANGED_CASES.items()]
runs += [(case, check_shard, (case, *arguments)) for case, arguments in SHARD_CASES.items()]
runs += [("shard-no-reuse", check_shard_no_reuse, ())]
runs += [(case, check_merge, (case, *arguments)) for case, arguments in MERGE_CASES.items()]
runs += [(case, check_merge_arguments, (case, arguments)) for case, arguments in MERGE_ARGUMENT_CASES.items()]
runs += [(case, check_gate, (case, *arguments)) for case, arguments in GATE_CASES.items()]
runs += [(case, check_base_step, (case, *arguments)) for case, arguments in BASE_STEP_CASES.items()]
runs += [(case, check_toolchain, (case, *arguments)) for case, arguments in TOOLCHAIN_CASES.items()]
runs += [(case, check_merge_flow, (case, *arguments)) for case, arguments in MERGE_FLOW_CASES.items()]
runs += [("workflow-merge-api-error", check_merge_api_error, ())]
runs += [("workflow-wiring", check_workflow_wiring, ())]
runs += [("workflow-timeouts", check_workflow_timeouts, ())]
runs += [(case, check_bundles, (case, *arguments)) for case, arguments in BUNDLE_CASES.items()]
runs += [("bundles-quick-fresh", check_bundles_quick, ())]
runs += [(case, check_optin_check, (case, *arguments)) for case, arguments in OPTIN_CHECK_CASES.items()]
runs += [(case, check_stall, (case, *arguments)) for case, arguments in STALL_CASES.items()]
runs += [(case, check_ci_base, (case, *arguments)) for case, arguments in CI_BASE_CASES.items()]
runs += [(case, check_ci_mtimes, (case,)) for case in CI_MTIMES_CASES]
runs += [(case, check_case, (case, expected)) for case, expected in CASES.items()]
runs += [(name, check_partition, arguments) for name, arguments in PARTITIONS.items()]
runs += [(name, check_imports, (name, *arguments)) for name, arguments in IMPORT_CASES.items()]
runs = [run for run in runs if selected(run[0])]
if not runs:
    print(f"고른 경우가 없습니다: {ONLY}")
    sys.exit(2)
def run_one(entry):
    name, check, arguments = entry
    try:
        check(*arguments)
        return (0, f"✔ {name}")
    except (AssertionError, OSError, UnicodeError, ValueError, KeyError, re.error, StopIteration,
            subprocess.SubprocessError) as error:
        return (1, f"✘ {name}: {error}")


if len(runs) > 1:
    import concurrent.futures
    import_rules()  # 스레드 시작 전에 캐시를 한 번 채운다
    workers = min(len(runs), max(2, os.cpu_count() or 4))
    failures = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for failed, line in pool.map(run_one, runs):
            print(line)
            failures += failed
else:
    failures = sum(attempt(name, check, *arguments) for name, check, arguments in runs)
total = len(runs)
print(f"검사 스크립트 회귀: {total}개 중 {total - failures}개 통과")
sys.exit(bool(failures))
