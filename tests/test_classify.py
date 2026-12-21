#!/usr/bin/env python3
"""Cross-OS classification test harness for invigilator.

Pure stdlib, zero install, runnable on Linux AND Windows unchanged:
    python tests/test_classify.py          (Linux / macOS)
    python tests\test_classify.py          (Windows)

Every path derives from this file's own directory (repo root walks up one
level) and the scratch transcripts use the system temp dir — no hardcoded
POSIX paths anywhere.
"""

import sys, json, os, tempfile, time

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
import supervisor as S

def T(role, content):
    return json.dumps({"type":"assistant" if role!="user" else "user","message":{"role":role,"content":content}}, ensure_ascii=False)

fail=0
def check(name, got, want):
    global fail
    ok = (got == want) if not isinstance(want, bool) else (got is want) if want in (True,False) else bool(got)
    if not ok and want is True: ok = got is True
    if not ok and want is False: ok = got is False
    if not ok and want is None: ok = got is None
    print(("PASS" if ok else "FAIL"), name)
    if not ok: fail+=1

e_pending = [json.loads(T("user",[{"type":"text","text":"go"}])), json.loads(T("assistant",[{"type":"text","text":"sure"},{"type":"tool_use","name":"Bash","input":{"command":"ls"}}]))]
check("pending->tuple", S._pending_tool(e_pending)[0]=="Bash", True)
e_done = [json.loads(T("assistant",[{"type":"tool_use","name":"Bash","input":{"command":"ls"}}])), json.loads(T("user",[{"type":"tool_result","tool_use_id":"x","content":"done"}]))]
check("completed->None", S._pending_tool(e_done) is None, True)

q, opts = S._question_info("Please choose how to proceed:\n1. Use API A\n2. Use API B\n3. Custom")
check("q", q=="Please choose how to proceed:", True)
check("opts", opts==["1. Use API A","2. Use API B","3. Custom"], True)
q2, opts2 = S._question_info("Any other questions? I can continue.")
check("q2", q2=="Any other questions? I can continue.", True)
check("opts2-empty", opts2==[], True)

def mkjsonl(entries):
    f = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, dir=tempfile.gettempdir())
    for e in entries: f.write(e+"\n") if isinstance(e,str) else f.write(json.dumps(e)+"\n")
    f.close(); os.utime(f.name, (time.time()-3600,)*2); return f.name

cfg = dict(S.DEFAULTS); cfg.update({"stuck_min_s":900,"stall_window_s":86400,"watch_mode":["auto","acceptEdits"]})
cfg["stall_markers"] = cfg["stall_markers"] + ["temporarily unavailable"]

j = mkjsonl([json.loads(T("user",[{"type":"text","text":"build"}])), e_pending[-1]])
st,det = S.classify("u1", {"jsonl":j,"mode":"auto"}, cfg, {})
check("perm->awaiting", st=="awaiting", True)
check("perm->allow-marker", "::allow::" in det, True)
os.unlink(j)

raw = mkjsonl([json.loads(T("user",[{"type":"text","text":"x"}])), e_pending[-1],
               {"type":"system","entrypoint":"claude-vscode","cwd":".",
                "level":"error",
                "error":{"message":"inference service temporarily unavailable",
                         "formatted":"inference service temporarily unavailable"},
                "timestamp":"2026-12-21T00:00:00.000Z"}])
os.utime(raw, (time.time()-3600,)*2)
st,det = S.classify("u2", {"jsonl":raw,"mode":"auto"}, cfg, {})
check("marker-beats-pending->stalled", st=="stalled", True)
os.unlink(raw)

# A stall-looking substring must NOT trip on metadata-only records: a model id /
# beta string embedding 502 (e.g. "claude-code-20250219") is not a provider error.
meta_raw = mkjsonl([json.loads(T("user",[{"type":"text","text":"done building"}])),
                    json.loads(T("assistant",[{"type":"text","text":"Finished."}]))])
with open(meta_raw,"a") as fh:
    fh.write(json.dumps({"type":"api-request","sessionId":"u2","id":"x",
                         "params":{"model":"zai-org/GLM-5.3-Flash",
                                   "betas":["claude-code-20250219"]}})+"\n")
os.utime(meta_raw, (time.time()-3600,)*2)
st,det = S.classify("u2b", {"jsonl":meta_raw,"mode":"auto"}, cfg, {})
check("metadata-502-not-stall", st=="finished", True)
os.unlink(meta_raw)

qj = mkjsonl([json.loads(T("user",[{"type":"text","text":"hi"}])), json.loads(T("assistant",[{"type":"text","text":"Which one?\n1. A\n2. B"}]))])
st,det = S.classify("u3", {"jsonl":qj,"mode":"auto"}, cfg, {})
check("q->awaiting", st=="awaiting", True)
check("q->options-in-detail", "::options::" in det, True)
os.unlink(qj)

pj = mkjsonl([json.loads(T("user",[{"type":"text","text":"hi"}])), json.loads(T("assistant",[{"type":"text","text":"Confirm before I proceed."}]))])
st,det = S.classify("u4", {"jsonl":pj,"mode":"auto"}, cfg, {})
check("plain->awaiting", st=="awaiting", True)
check("plain-no-markers", ("::allow::" not in det) and ("::options::" not in det), True)
os.unlink(pj)

calls=[]
S.send_mail = lambda cfg, subj, body, code=None: (calls.append((subj,body,code)) or True)
meta={"cwd":ROOT,"mode":"auto","jsonl":"/nonexistent"}
S.page_for("u-x", meta, "awaiting", "wants to run: Bash {'command':'ls'} ::allow::", "cc-ab12", cfg, {})
S.page_for("u-y", meta, "awaiting", "Which one? ::options:: 1. A || 2. B", "cc-cd34", cfg, {})
allow_body = [b for _,b,_ in calls if "Allow" in b][0]
opt_body   = [b for _,b,_ in calls if "number/letter" in b][0]
check("allow-body", ("Allow" in allow_body and "Deny" in allow_body and "ls" in allow_body), True)
check("opt-body", ("1. A" in opt_body and "2. B" in opt_body), True)

print("\n== failures:", fail)
sys.exit(1 if fail else 0)
