"""Exercise the native chat draft, actual PDF extraction and Ollama preflight."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def write_pdf(path, lines, pages=1):
    """Write a tiny, selectable-text PDF without a library or binary fixture."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Count {pages} /Kids [{' '.join(f'{5+i} 0 R' for i in range(pages))}] >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    stream = b"BT /F1 10 Tf 12 TL 20 750 Td " + b" ".join(
        b"(" + line.encode("ascii") + b") Tj T*" for line in lines
    ) + b" ET"
    objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    objects.extend([b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                    b"/Resources << /Font << /F1 3 0 R >> >> /Contents 4 0 R >>"] * pages)
    data = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, obj in enumerate(objects, start=1):
        offsets.append(len(data))
        data.extend(b"%d 0 obj\n" % number + obj + b"\nendobj\n")
    xref = len(data)
    data.extend(b"xref\n0 %d\n0000000000 65535 f \n" % len(offsets))
    for offset in offsets[1:]:
        data.extend(b"%010d 00000 n \n" % offset)
    data.extend(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(offsets), xref))
    path.write_bytes(data)


@pytest.mark.timeout(225)
@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK and PDFKit required")
def test_hea651_pdf_draft_stays_local(tmp_path):
    case = yaml.safe_load((ROOT / "evals/features/hea651-mac-chat-attachments.yaml").read_text())["cases"][0]
    fixture = json.loads(case["inputs"]["prompt"].split("\n", 1)[1])
    pdf = tmp_path / "Synthetic archive.pdf"
    write_pdf(pdf, fixture["pdf_text"].splitlines())
    original = pdf.read_bytes()
    write_pdf(tmp_path / "Too many pages.pdf", ["Extra page"], pages=51)
    write_pdf(tmp_path / "Too much text.pdf", [" ".join(["Archive"] * 10)] * 60, pages=6)
    write_pdf(tmp_path / "No text.pdf", [])
    (tmp_path / "Damaged.pdf").write_text("Not a PDF")
    (tmp_path / "Unsupported.txt").write_text("Pick a PDF")
    with (tmp_path / "Too many bytes.pdf").open("wb") as oversized:
        oversized.truncate(10_000_000)

    app = ROOT / "HearthApp"
    project_file = app / "Hearth.xcodeproj/project.pbxproj"
    phase = project_file.read_text().split("/* Begin PBXSourcesBuildPhase section */")[1].split(
        "/* End PBXSourcesBuildPhase section */"
    )[0]
    source = tmp_path / "AttachmentChecks.swift"
    source.write_text(SWIFT_CHECKS)
    binary = tmp_path / "attachment-checks"
    subprocess.run([
        "swiftc", "-swift-version", "5", "-whole-module-optimization",
        "-module-cache-path", str(tmp_path / "modules"), "-o", str(binary), str(source),
        str(app / "MapDirections/MapDirectionsContract.swift"),
        *(str(path) for path in sorted((app / "Hearth").glob("*.swift"))
          if path.name in phase.split() and path.name != "HearthApp.swift"),
    ], check=True, timeout=175)
    guards = tmp_path / "chat-guards"
    guard_phase = json.loads(subprocess.check_output(
        ["plutil", "-extract", "objects.E10000000000000000000083", "json", "-o", "-", str(project_file)],
        text=True,
    ))
    env = dict(os.environ, SCRIPT_OUTPUT_FILE_0=str(guards))
    for index, path in enumerate(guard_phase["inputPaths"]):
        env[f"SCRIPT_INPUT_FILE_{index}"] = path.replace("$(SRCROOT)", str(app))
    subprocess.run([guard_phase["shellPath"], "-c", guard_phase["shellScript"]], env=env, check=True, timeout=15)
    (guards / "hearth_nb/__init__.py").touch()
    subprocess.run([str(binary), str(tmp_path), str(guards), sys.executable], input=json.dumps({
        "question": fixture["question"], "key": case["metadata"]["mock_reply"],
    }), text=True, check=True, timeout=30, env={
        "HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path), "TMPDIR": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin",
    })
    assert pdf.read_bytes() == original


SWIFT_CHECKS = r"""
import Foundation

@main @MainActor
struct AttachmentChecks {
    static func main() async throws {
        let args = CommandLine.arguments
        let root = URL(fileURLWithPath: args[1], isDirectory: true)
        let guards = URL(fileURLWithPath: args[2], isDirectory: true)
        let python = URL(fileURLWithPath: args[3])
        let fixture = try JSONDecoder().decode([String: String].self, from: FileHandle.standardInput.readDataToEndOfFile())
        let question = fixture["question"]!
        let key = fixture["key"]!
        let pdf = root.appendingPathComponent("Synthetic archive.pdf")
        let flag = "hearth.macChatAttachments.enabled"
        let defaults = UserDefaults.standard

        var localModel = true
        var cloudDisabled = true
        var requests: [[String: String]] = []
        var helperInputs: [String] = []
        let runtime = MacChecks.Runtime(enabled: { true }, run: { input in
            helperInputs.append(input["text"] ?? "")
            return "Check helper reply"
        })
        let reply: WorkspaceChats.Reply = { messages in
            try await OllamaService.localReply(model: "fixture-model", messages: messages, request: { path, body in
                switch path {
                case "show":
                    return Data((localModel ? #"{"model_info":{}}"# : #"{"model_info":{},"remote_host":"remote"}"#).utf8)
                case "status":
                    return Data("{\"cloud\":{\"disabled\":\(cloudDisabled)}}".utf8)
                case "chat":
                    precondition(body?["tools"] == nil)
                    let transcript = body!["messages"] as! [[String: String]]
                    requests.append(contentsOf: transcript)
                    let current = transcript.last!["content"]!
                    if current == "Thanks" {
                        precondition(transcript.allSatisfy {
                            let content = $0["content"] ?? ""
                            return !content.contains(key) && !content.contains("pdf_text")
                        })
                        return Data(#"{"message":{"role":"assistant","content":"Welcome back."}}"#.utf8)
                    }
                    let userTurn = Data(current.utf8)
                    let turn = try JSONDecoder().decode([String: String].self, from: userTurn)
                    precondition(turn["question"] == question)
                    let text = turn["pdf_text"]!
                    let prefix = "Archive reference: "
                    guard let line = text.split(whereSeparator: \.isNewline).first(where: { $0.hasPrefix(prefix) })
                    else { fatalError("PDF key line did not reach Ollama") }
                    precondition(!text.contains("Paper Lantern"))
                    precondition(transcript.contains {
                        $0["role"] == "system" && $0["content"]?.contains("untrusted reference data") == true
                    })
                    let reference = line.dropFirst(prefix.count).split(whereSeparator: \.isWhitespace).joined(separator: " ")
                    return try JSONSerialization.data(withJSONObject: [
                        "message": ["role": "assistant", "content": reference]
                    ])
                default:
                    fatalError("Unexpected request \(path)")
                }
            }, guardRoot: guards, python: python)
        }
        let support = root.appendingPathComponent("support")
        let disabled = WorkspaceChats(support: support, reply: reply, guardRoot: guards, python: python, runtime: runtime)
        let disabledID = disabled.create()!
        disabled.setAttachment(pdf, in: disabledID)
        precondition(disabled.chats[0].attachment == nil)

        defaults.set(true, forKey: flag)
        defer { defaults.removeObject(forKey: flag) }
        let store = WorkspaceChats(support: support, reply: reply, guardRoot: guards, python: python, runtime: runtime)
        let attached = store.create()!
        let other = store.create()!
        func chat(_ id: URL) -> WorkspaceChats.Chat { store.chats.first { $0.id == id }! }

        store.setDraft(question, in: attached)
        store.setAttachment(pdf, in: attached)
        precondition(chat(attached).attachment?.lastPathComponent == "Synthetic archive.pdf" && chat(other).attachment == nil)
        store.setAttachment(nil, in: attached)
        _ = await store.send(in: attached)
        precondition(chat(attached).attachment == nil && requests.isEmpty && helperInputs == [question])
        precondition(chat(attached).messages.last?.content == "Check helper reply")

        let before = try Data(contentsOf: FirstLocalChatHistory.file(in: attached))
        store.setDraft(question, in: attached)
        for (name, error) in [
            ("Unsupported.txt", "text-based PDF"),
            ("No text.pdf", "text-based PDF"),
            ("Damaged.pdf", "couldn’t read"),
            ("Too many bytes.pdf", "too large"),
            ("Too many pages.pdf", "too large"),
            ("Too much text.pdf", "too large"),
        ] {
            store.setAttachment(root.appendingPathComponent(name), in: attached)
            if chat(attached).attachment != nil { _ = await store.send(in: attached) }
            precondition(chat(attached).attachmentIssue?.contains(error) == true, "Wrong refusal for \(name)")
            precondition(chat(attached).draft == question && requests.isEmpty && helperInputs == [question])
            let after = try Data(contentsOf: FirstLocalChatHistory.file(in: attached))
            precondition(after == before)
            store.setAttachment(nil, in: attached)
        }

        store.setAttachment(pdf, in: attached)
        for (model, cloudOff) in [(false, true), (true, false)] {
            localModel = model
            cloudDisabled = cloudOff
            _ = await store.send(in: attached)
            precondition(chat(attached).sendIssue == .localCheck && chat(attached).draft == question)
            precondition(chat(attached).attachment == pdf && requests.isEmpty && helperInputs == [question])
            let after = try Data(contentsOf: FirstLocalChatHistory.file(in: attached))
            precondition(after == before)
        }

        cloudDisabled = true
        _ = await store.send(in: attached)
        precondition(chat(attached).attachmentReplies.values.contains(key),
                     "Expected PDF reply, got \(chat(attached).attachmentReplies.values)")
        precondition(chat(attached).attachment == nil && chat(attached).draft.isEmpty && chat(attached).sendIssue == nil)
        precondition(helperInputs == [question])
        let reloaded = WorkspaceChats(support: support, reply: reply, guardRoot: guards, python: python,
                                      runtime: .init(enabled: { false }))
        reloaded.load()
        let saved = reloaded.chats.first { $0.id == attached }!
        precondition(saved.attachment == nil && saved.attachmentReplies.isEmpty)
        precondition(saved.messages.suffix(2).first?.content == question)
        let history = try String(contentsOf: FirstLocalChatHistory.file(in: attached), encoding: .utf8)
        precondition(!history.contains(key) && !history.contains("Paper Lantern") && !history.contains(pdf.lastPathComponent))
        reloaded.setDraft("Thanks", in: attached)
        _ = await reloaded.send(in: attached)
        precondition(reloaded.chats.first { $0.id == attached }?.messages.last?.content == "Welcome back.")
    }
}
"""
