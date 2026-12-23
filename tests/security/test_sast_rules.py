"""#946: the SAST gate's own rules, run on the real semgrep.

Each sample's last word on a line, after ``!``, is the rule that must find it; a line
without one must have no finding. The ``security`` CI job installs semgrep.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest
import yaml

import scf_policy.sast_gate as sast_gate

pytestmark = [
    pytest.mark.security,
    pytest.mark.skipif(shutil.which("semgrep") is None, reason="semgrep is not installed"),
]

TYPESCRIPT = """\
import { exec, spawn } from "node:child_process";
import * as cp from "child_process";
exec("ls " + dir); // !js-shell-command
exec("ls");
cp.execSync(`rm ${dir}`); // !js-shell-command
cp.execSync("ls");
/re/.exec(text);
spawn(cmd, args, { shell: true }); // !js-spawn-shell
spawn("ls", args);
eval(code); // !js-eval
eval("1 + 1");
new Function("a", body); // !js-eval
const agent = new https.Agent({ rejectUnauthorized: false }); // !js-tls-not-verified
process.env.NODE_TLS_REJECT_UNAUTHORIZED = "0"; // !js-tls-not-verified
el.innerHTML = html; // !js-unescaped-html
el.innerHTML = "";
db.query(`select * from t where id = ${id}`); // !js-sql-built-from-text
db.query("select * from t where id = " + id); // !js-sql-built-from-text
db.query("select * from t where id = $1", [id]);
crypto.createHash("md5").update(x); // !js-weak-hash
crypto.createHash("sha256").update(x);
eval(code); // nosemgrep !js-eval
"""
JAVASCRIPT = """\
const { exec } = require("child_process");
const cp = require("node:child_process");
exec(cmd); // !js-shell-command
cp.exec("a" + b); // !js-shell-command
require("child_process").exec(cmd); // !js-shell-command
cp.execFile("ls", [dir]);
"""
TSX = """\
export const A = (p: { h: string }) => (
  <div dangerouslySetInnerHTML={{ __html: p.h }} /> // !js-unescaped-html
);
export const B = () => <div title="eval(x)">text</div>;
"""
CSHARP = """\
class A {
  void M(string x) {
    var f = new BinaryFormatter(); // !csharp-unsafe-deserializer
    Process.Start("cmd.exe", "/c " + x); // !csharp-shell-command
    Process.Start("/bin/bash", $"-c {x}"); // !csharp-shell-command
    Process.Start("cmd.exe", "/c dir");
    Process.Start("git", "status " + x);
    var p = new ProcessStartInfo { FileName = "bash", Arguments = x }; // !csharp-shell-command
    h.ServerCertificateCustomValidationCallback = (a, b, c, d) => true; // !csharp-tls-not-verified
    h.ServerCertificateCustomValidationCallback = (a, b, c, d) => Check(b);
    y = HttpClientHandler.DangerousAcceptAnyServerCertificateValidator; // !csharp-tls-not-verified
    X.ServerCertificateValidationCallback += (a, b, c, d) => true; // !csharp-tls-not-verified
    s.TypeNameHandling = TypeNameHandling.All; // !csharp-type-name-handling
    s.TypeNameHandling = TypeNameHandling.None;
    var c1 = new SqlCommand("select * from t where id=" + x, conn); // !csharp-sql-built-from-text
    var c2 = new SqlCommand($"select * from t where id={x}", conn); // !csharp-sql-built-from-text
    var c3 = new SqlCommand("select * from t where id=@id", conn);
    ctx.Users.FromSqlRaw($"select * from u where n={x}"); // !csharp-sql-built-from-text
    ctx.Users.FromSqlInterpolated($"select * from u where n={x}");
    var m = MD5.Create(); // !csharp-weak-hash
    var k = SHA256.HashData(b);
  }
}
"""
GO = """\
package main

func m(x string) {
	exec.Command("sh", "-c", x).Run() // !go-shell-command
	exec.Command("sh", "-c", "ls").Run()
	exec.Command("git", "log", x).Run()
	c := &tls.Config{InsecureSkipVerify: true} // !go-tls-not-verified
	db.Query(fmt.Sprintf("select %s", x)) // !go-sql-built-from-text
	db.QueryContext(ctx, "select "+x) // !go-sql-built-from-text
	db.Query("select $1", x)
	t := template.HTML(x) // !go-unescaped-html
	h := md5.Sum(b) // !go-weak-hash
	k := sha256.Sum256(b)
}
"""
JAVA = """\
class F {
  void m(String x) throws Exception {
    Runtime.getRuntime().exec("ls " + x); // !java-shell-command
    Runtime.getRuntime().exec(new String[] {"ls", x});
    Runtime.getRuntime().exec(new String[] {"sh", "-c", x}); // !java-shell-command
    new ProcessBuilder("bash", "-c", x).start(); // !java-shell-command
    new ProcessBuilder("git", "log", x).start();
    new ObjectInputStream(in); // !java-unsafe-deserializer
    st.executeQuery("select " + x); // !java-sql-built-from-text
    st.executeQuery("select 1");
    MessageDigest.getInstance("MD5"); // !java-weak-hash
    MessageDigest.getInstance("SHA-256");
    c.setHostnameVerifier((h, s) -> true); // !java-tls-not-verified
  }
  static class T implements X509TrustManager {
    public void checkServerTrusted(X509Certificate[] c, String a) { } // !java-tls-not-verified
  }
}
"""
RUST = """\
fn m(x: &str) {
    Command::new("sh").arg("-c").arg(x).status(); // !rust-shell-command
    Command::new("sh").arg("-c").arg("ls").status();
    Command::new("git").arg("log").arg(x).status();
    let c = Client::builder().danger_accept_invalid_certs(true).build(); // !rust-tls-not-verified
    sqlx::query(&format!("select {}", x)); // !rust-sql-built-from-text
    sqlx::query("select 1");
    let d = md5::compute(b); // !rust-weak-hash
}
"""
SAMPLES = {
    "web/a.ts": TYPESCRIPT,
    "web/b.mts": TYPESCRIPT,
    "web/c.js": JAVASCRIPT,
    "web/d.tsx": TSX,
    # a path semgrep leaves out by default is analysed too
    "tests/E.cs": CSHARP,
    "vendor/f.go": GO,
    "src/G.java": JAVA,
    "src/h.rs": RUST,
}


def test_every_rule_finds_its_lines_and_no_other() -> None:
    result = sast_gate.run_sast(dict(SAMPLES), severity="low")

    marked = {
        (path, number, match[1])
        for path, text in SAMPLES.items()
        for number, line in enumerate(text.splitlines(), start=1)
        if (match := re.search(r"!([\w-]+)$", line))
    }
    assert {(f.file, f.line, f.rule) for f in result.findings} == marked
    assert (result.reasons, result.unavailable, result.notes) == ([], [], [])
    rules = Path(sast_gate.__file__).with_name("sast_rules.yaml").read_text()
    assert {r["id"] for r in yaml.safe_load(rules)["rules"]} == {rule for *_, rule in marked}


def test_a_primary_constructor_does_not_hide_the_rest_of_the_file() -> None:
    text = "class A(int b)\n{\n    object M() => MD5.Create();\n}\n"

    result = sast_gate.run_sast({"A.cs": text}, severity="medium")

    assert [(f.line, f.rule) for f in result.findings] == [(3, "csharp-weak-hash")]
    assert len(result.notes) == 1 and "line 1" in result.notes[0]


def test_a_file_that_does_not_parse_is_never_a_pass() -> None:
    result = sast_gate.run_sast({"a.ts": "def broken(:\n}}}} ((( class eval(x)\n"})

    assert result.status == "could_not_verify"
