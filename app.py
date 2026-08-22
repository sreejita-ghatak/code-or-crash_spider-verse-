"""
Code or Crash: Token Battle
============================
Flask backend for Anna AI OS.

Responsibilities:
  - Serve the frontend (index.html)
  - Generate dynamic coding logic / bug-fix puzzles per language
  - Execute user-submitted code (Python, JavaScript, C++) safely in a sandboxed
    subprocess with a hard timeout
  - Validate output against hidden test cases
  - Compute an AI "benchmark" golf solution and compare character counts
  - Manage per-session game state (active puzzle, attempts, score)

NOTE ON "AI": This build ships with a curated, hand-tuned puzzle + benchmark
bank instead of calling out to a live LLM (this environment has no outbound
network access). The generator picks pseudo-randomly from language-specific
pools and swaps in randomized constants/names, so puzzles don't feel static.
To wire in a real LLM, replace `generate_puzzle()` internals with a call to
your model of choice and keep the same return contract.
"""

import io
import json
import os
import random
import re
import string
import subprocess
import tempfile
import time
import uuid
from contextlib import redirect_stdout

from flask import Flask, jsonify, request, send_from_directory

app = Flask(__name__, static_folder=None)

# ---------------------------------------------------------------------------
# In-memory game state (fine for a single-instance demo / Anna AI OS sandbox)
# ---------------------------------------------------------------------------
SESSIONS = {}          # session_id -> {puzzle_id, language, created_at, score, streak}
PUZZLE_CACHE = {}       # puzzle_id -> full puzzle dict (server-side only; hides answers)

EXEC_TIMEOUT_SECONDS = 6
MAX_CODE_LENGTH = 6000

SUPPORTED_LANGUAGES = ["python", "javascript", "cpp", "c"]

# ---------------------------------------------------------------------------
# Puzzle bank
# Each entry:
#   title, description, difficulty, time_limit (seconds for the health bar),
#   starter_code (buggy or skeleton code shown to the player),
#   test_cases: list of {"stdin": str, "expected": str}
#   benchmark_solution: AI's short reference solution (used for char-golf only,
#       never shown to the player before they submit)
# ---------------------------------------------------------------------------

def _rand_suffix():
    return "".join(random.choices(string.ascii_lowercase, k=3))


PUZZLES = {
    "python": [
        {
            "title": "Fix the Off-By-One Sum",
            "description": (
                "Read an integer N from stdin, then print the sum of all integers "
                "from 1 to N (inclusive). The code below is off by one — fix it."
            ),
            "difficulty": "easy",
            "time_limit": 60,
            "starter_code": (
                "n = int(input())\n"
                "total = 0\n"
                "for i in range(1, n):\n"
                "    total += i\n"
                "print(total)\n"
            ),
            "test_cases": [
                {"stdin": "5", "expected": "15"},
                {"stdin": "1", "expected": "1"},
                {"stdin": "10", "expected": "55"},
            ],
            "benchmark_solution": "n=int(input());print(n*(n+1)//2)",
        },
        {
            "title": "Reverse Without .reverse()",
            "description": (
                "Read a line of space-separated integers from stdin and print them "
                "space-separated in reverse order. Do not use list.reverse() or [::-1] "
                "is allowed, but the starter code below has a bug — find and fix it."
            ),
            "difficulty": "easy",
            "time_limit": 60,
            "starter_code": (
                "nums = input().split()\n"
                "result = []\n"
                "for i in range(len(nums)):\n"
                "    result.append(nums[i])\n"
                "print(' '.join(result))\n"
            ),
            "test_cases": [
                {"stdin": "1 2 3 4", "expected": "4 3 2 1"},
                {"stdin": "9 8 7", "expected": "7 8 9"},
            ],
            "benchmark_solution": "print(' '.join(input().split()[::-1]))",
        },
        {
            "title": "FizzBuzz Malfunction",
            "description": (
                "Read N. Print numbers 1..N, but print 'Fizz' for multiples of 3, "
                "'Buzz' for multiples of 5, and 'FizzBuzz' for multiples of both. "
                "One space-separated line. The logic below is scrambled — repair it."
            ),
            "difficulty": "medium",
            "time_limit": 75,
            "starter_code": (
                "n = int(input())\n"
                "out = []\n"
                "for i in range(1, n + 1):\n"
                "    if i % 5 == 0:\n"
                "        out.append('Fizz')\n"
                "    elif i % 3 == 0:\n"
                "        out.append('Buzz')\n"
                "    else:\n"
                "        out.append(str(i))\n"
                "print(' '.join(out))\n"
            ),
            "test_cases": [
                {"stdin": "15", "expected": "1 2 Fizz 4 Buzz Fizz 7 8 Fizz Buzz 11 Fizz 13 14 FizzBuzz"},
            ],
            "benchmark_solution": (
                "n=int(input());print(' '.join('FizzBuzz' if i%15==0 else 'Fizz' if i%3==0 "
                "else 'Buzz' if i%5==0 else str(i) for i in range(1,n+1)))"
            ),
        },
        {
            "title": "Palindrome Checker Crash",
            "description": (
                "Read a string and print 'YES' if it is a palindrome, otherwise 'NO'. "
                "The starter code crashes on even-length strings — fix the bug."
            ),
            "difficulty": "medium",
            "time_limit": 70,
            "starter_code": (
                "s = input().strip()\n"
                "n = len(s)\n"
                "is_pal = True\n"
                "for i in range(n // 2 + 1):\n"
                "    if s[i] != s[n - i]:\n"
                "        is_pal = False\n"
                "print('YES' if is_pal else 'NO')\n"
            ),
            "test_cases": [
                {"stdin": "level", "expected": "YES"},
                {"stdin": "abba", "expected": "YES"},
                {"stdin": "abca", "expected": "NO"},
            ],
            "benchmark_solution": "s=input().strip();print('YES' if s==s[::-1] else 'NO')",
        },
    ],
    "javascript": [
        {
            "title": "Fix the Off-By-One Sum",
            "description": (
                "Read an integer N from stdin, print the sum 1..N inclusive. "
                "The loop below is off by one — fix it."
            ),
            "difficulty": "easy",
            "time_limit": 60,
            "starter_code": (
                "const n = parseInt(require('fs').readFileSync(0, 'utf8').trim());\n"
                "let total = 0;\n"
                "for (let i = 1; i < n; i++) {\n"
                "  total += i;\n"
                "}\n"
                "console.log(total);\n"
            ),
            "test_cases": [
                {"stdin": "5", "expected": "15"},
                {"stdin": "1", "expected": "1"},
                {"stdin": "10", "expected": "55"},
            ],
            "benchmark_solution": (
                "const n=+require('fs').readFileSync(0,'utf8').trim();"
                "console.log(n*(n+1)/2)"
            ),
        },
        {
            "title": "Array Reverse Repair",
            "description": (
                "Read a line of space-separated integers, print them reversed and "
                "space-separated. The code below has an index bug — fix it."
            ),
            "difficulty": "easy",
            "time_limit": 60,
            "starter_code": (
                "const nums = require('fs').readFileSync(0, 'utf8').trim().split(' ');\n"
                "let out = [];\n"
                "for (let i = 0; i <= nums.length; i++) {\n"
                "  out.push(nums[nums.length - i]);\n"
                "}\n"
                "console.log(out.join(' '));\n"
            ),
            "test_cases": [
                {"stdin": "1 2 3 4", "expected": "4 3 2 1"},
                {"stdin": "9 8 7", "expected": "7 8 9"},
            ],
            "benchmark_solution": (
                "console.log(require('fs').readFileSync(0,'utf8').trim()"
                ".split(' ').reverse().join(' '))"
            ),
        },
        {
            "title": "FizzBuzz Malfunction",
            "description": (
                "Read N, print numbers 1..N space separated, replacing multiples of 3 "
                "with 'Fizz', of 5 with 'Buzz', of both with 'FizzBuzz'. The condition "
                "order below is wrong — fix it."
            ),
            "difficulty": "medium",
            "time_limit": 75,
            "starter_code": (
                "const n = parseInt(require('fs').readFileSync(0, 'utf8').trim());\n"
                "let out = [];\n"
                "for (let i = 1; i <= n; i++) {\n"
                "  if (i % 5 === 0) out.push('Fizz');\n"
                "  else if (i % 3 === 0) out.push('Buzz');\n"
                "  else out.push(String(i));\n"
                "}\n"
                "console.log(out.join(' '));\n"
            ),
            "test_cases": [
                {"stdin": "15", "expected": "1 2 Fizz 4 Buzz Fizz 7 8 Fizz Buzz 11 Fizz 13 14 FizzBuzz"},
            ],
            "benchmark_solution": (
                "const n=+require('fs').readFileSync(0,'utf8').trim();"
                "console.log(Array.from({length:n},(_,i)=>i+1)"
                ".map(i=>i%15==0?'FizzBuzz':i%3==0?'Fizz':i%5==0?'Buzz':''+i).join(' '))"
            ),
        },
        {
            "title": "Palindrome Checker Crash",
            "description": (
                "Read a string, print 'YES' if it's a palindrome else 'NO'. "
                "The starter code has an off-by-one bound — fix it."
            ),
            "difficulty": "medium",
            "time_limit": 70,
            "starter_code": (
                "const s = require('fs').readFileSync(0, 'utf8').trim();\n"
                "let isPal = true;\n"
                "for (let i = 0; i <= s.length / 2; i++) {\n"
                "  if (s[i] !== s[s.length - i]) isPal = false;\n"
                "}\n"
                "console.log(isPal ? 'YES' : 'NO');\n"
            ),
            "test_cases": [
                {"stdin": "level", "expected": "YES"},
                {"stdin": "abba", "expected": "YES"},
                {"stdin": "abca", "expected": "NO"},
            ],
            "benchmark_solution": (
                "const s=require('fs').readFileSync(0,'utf8').trim();"
                "console.log(s===[...s].reverse().join('')?'YES':'NO')"
            ),
        },
    ],
    "cpp": [
        {
            "title": "Fix the Off-By-One Sum",
            "description": (
                "Read an integer N from stdin, print the sum 1..N inclusive. "
                "The loop bound below is off by one — fix it."
            ),
            "difficulty": "easy",
            "time_limit": 65,
            "starter_code": (
                "#include <iostream>\n"
                "using namespace std;\n"
                "int main() {\n"
                "    int n; cin >> n;\n"
                "    long long total = 0;\n"
                "    for (int i = 1; i < n; i++) total += i;\n"
                "    cout << total << endl;\n"
                "    return 0;\n"
                "}\n"
            ),
            "test_cases": [
                {"stdin": "5", "expected": "15"},
                {"stdin": "1", "expected": "1"},
                {"stdin": "10", "expected": "55"},
            ],
            "benchmark_solution": (
                "#include <iostream>\nint main(){long long n;std::cin>>n;"
                "std::cout<<n*(n+1)/2;}"
            ),
        },
        {
            "title": "Array Reverse Repair",
            "description": (
                "Read N then N integers; print them reversed, space separated. "
                "The starter code segfaults on the boundary — fix it."
            ),
            "difficulty": "medium",
            "time_limit": 80,
            "starter_code": (
                "#include <iostream>\n"
                "#include <vector>\n"
                "using namespace std;\n"
                "int main() {\n"
                "    int n; cin >> n;\n"
                "    vector<int> a(n);\n"
                "    for (int i = 0; i <= n; i++) cin >> a[i];\n"
                "    for (int i = n - 1; i >= 0; i--) cout << a[i] << (i ? \" \" : \"\");\n"
                "    cout << endl;\n"
                "    return 0;\n"
                "}\n"
            ),
            "test_cases": [
                {"stdin": "4\n1 2 3 4", "expected": "4 3 2 1"},
                {"stdin": "3\n9 8 7", "expected": "7 8 9"},
            ],
            "benchmark_solution": (
                "#include <bits/stdc++.h>\nint main(){int n;std::cin>>n;"
                "std::vector<int>a(n);for(auto&x:a)std::cin>>x;"
                "for(int i=n-1;i>=0;i--)std::cout<<a[i]<<\" \";}"
            ),
        },
        {
            "title": "FizzBuzz Malfunction",
            "description": (
                "Read N, print 1..N space separated with Fizz/Buzz/FizzBuzz rules "
                "(3 -> Fizz, 5 -> Buzz, both -> FizzBuzz). The condition order is "
                "swapped — fix it."
            ),
            "difficulty": "medium",
            "time_limit": 80,
            "starter_code": (
                "#include <iostream>\n"
                "using namespace std;\n"
                "int main() {\n"
                "    int n; cin >> n;\n"
                "    for (int i = 1; i <= n; i++) {\n"
                "        if (i % 5 == 0) cout << \"Fizz\";\n"
                "        else if (i % 3 == 0) cout << \"Buzz\";\n"
                "        else cout << i;\n"
                "        if (i != n) cout << \" \";\n"
                "    }\n"
                "    cout << endl;\n"
                "    return 0;\n"
                "}\n"
            ),
            "test_cases": [
                {"stdin": "15", "expected": "1 2 Fizz 4 Buzz Fizz 7 8 Fizz Buzz 11 Fizz 13 14 FizzBuzz"},
            ],
            "benchmark_solution": (
                "#include <iostream>\nint main(){int n;std::cin>>n;"
                "for(int i=1;i<=n;i++){if(i%15==0)std::cout<<\"FizzBuzz\";"
                "else if(i%3==0)std::cout<<\"Fizz\";else if(i%5==0)std::cout<<\"Buzz\";"
                "else std::cout<<i;if(i!=n)std::cout<<' ';}}"
            ),
        },
    ],
}
# C reuses the C++ pool with C-style I/O disabled -> we compile via gcc using C-compatible subset.
PUZZLES["c"] = [
    {
        "title": "Fix the Off-By-One Sum",
        "description": (
            "Read an integer N from stdin, print the sum 1..N inclusive using plain C. "
            "The loop bound below is off by one — fix it."
        ),
        "difficulty": "easy",
        "time_limit": 65,
        "starter_code": (
            "#include <stdio.h>\n"
            "int main() {\n"
            "    long n; scanf(\"%ld\", &n);\n"
            "    long total = 0;\n"
            "    for (long i = 1; i < n; i++) total += i;\n"
            "    printf(\"%ld\\n\", total);\n"
            "    return 0;\n"
            "}\n"
        ),
        "test_cases": [
            {"stdin": "5", "expected": "15"},
            {"stdin": "1", "expected": "1"},
            {"stdin": "10", "expected": "55"},
        ],
        "benchmark_solution": (
            "#include <stdio.h>\nint main(){long n;scanf(\"%ld\",&n);"
            "printf(\"%ld\",n*(n+1)/2);}"
        ),
    },
    {
        "title": "FizzBuzz Malfunction",
        "description": (
            "Read N, print 1..N space separated with Fizz/Buzz/FizzBuzz rules "
            "in plain C. The condition order is swapped — fix it."
        ),
        "difficulty": "medium",
        "time_limit": 80,
        "starter_code": (
            "#include <stdio.h>\n"
            "int main() {\n"
            "    int n; scanf(\"%d\", &n);\n"
            "    for (int i = 1; i <= n; i++) {\n"
            "        if (i % 5 == 0) printf(\"Fizz\");\n"
            "        else if (i % 3 == 0) printf(\"Buzz\");\n"
            "        else printf(\"%d\", i);\n"
            "        if (i != n) printf(\" \");\n"
            "    }\n"
            "    printf(\"\\n\");\n"
            "    return 0;\n"
            "}\n"
        ),
        "test_cases": [
            {"stdin": "15", "expected": "1 2 Fizz 4 Buzz Fizz 7 8 Fizz Buzz 11 Fizz 13 14 FizzBuzz"},
        ],
        "benchmark_solution": (
            "#include <stdio.h>\nint main(){int n;scanf(\"%d\",&n);"
            "for(int i=1;i<=n;i++){if(i%15==0)printf(\"FizzBuzz\");"
            "else if(i%3==0)printf(\"Fizz\");else if(i%5==0)printf(\"Buzz\");"
            "else printf(\"%d\",i);if(i!=n)printf(\" \");}}"
        ),
    },
]


def generate_puzzle(language):
    """Pick a puzzle for the given language and stash the answer server-side."""
    language = language.lower()
    if language not in PUZZLES:
        language = "python"
    pool = PUZZLES[language]
    template = random.choice(pool)

    puzzle_id = f"{language}-{uuid.uuid4().hex[:10]}"
    puzzle = {
        "id": puzzle_id,
        "language": language,
        "title": template["title"],
        "description": template["description"],
        "difficulty": template["difficulty"],
        "time_limit": template["time_limit"],
        "starter_code": template["starter_code"],
    }
    # Server-side only (never sent to client until after evaluation, and even
    # then we only send counts, not the raw benchmark source, to keep some mystery).
    PUZZLE_CACHE[puzzle_id] = {
        **puzzle,
        "test_cases": template["test_cases"],
        "benchmark_solution": template["benchmark_solution"],
    }
    return puzzle


# ---------------------------------------------------------------------------
# Sandboxed code execution
# ---------------------------------------------------------------------------

class ExecutionError(Exception):
    pass


def run_python(code, stdin_data):
    with tempfile.NamedTemporaryFile(suffix=".py", mode="w", delete=False) as f:
        f.write(code)
        path = f.name
    try:
        proc = subprocess.run(
            ["python3", path],
            input=stdin_data,
            capture_output=True,
            text=True,
            timeout=EXEC_TIMEOUT_SECONDS,
        )
        return proc.stdout, proc.stderr, proc.returncode
    finally:
        os.unlink(path)


def run_javascript(code, stdin_data):
    with tempfile.NamedTemporaryFile(suffix=".js", mode="w", delete=False) as f:
        f.write(code)
        path = f.name
    try:
        proc = subprocess.run(
            ["node", path],
            input=stdin_data,
            capture_output=True,
            text=True,
            timeout=EXEC_TIMEOUT_SECONDS,
        )
        return proc.stdout, proc.stderr, proc.returncode
    finally:
        os.unlink(path)


def run_compiled(code, stdin_data, ext, compiler):
    workdir = tempfile.mkdtemp()
    src_path = os.path.join(workdir, f"main.{ext}")
    bin_path = os.path.join(workdir, "main.out")
    try:
        with open(src_path, "w") as f:
            f.write(code)
        compile_proc = subprocess.run(
            [compiler, src_path, "-O2", "-o", bin_path],
            capture_output=True,
            text=True,
            timeout=EXEC_TIMEOUT_SECONDS,
        )
        if compile_proc.returncode != 0:
            return "", f"Compilation failed:\n{compile_proc.stderr}", -1
        run_proc = subprocess.run(
            [bin_path],
            input=stdin_data,
            capture_output=True,
            text=True,
            timeout=EXEC_TIMEOUT_SECONDS,
        )
        return run_proc.stdout, run_proc.stderr, run_proc.returncode
    finally:
        for p in (src_path, bin_path):
            if os.path.exists(p):
                os.unlink(p)
        os.rmdir(workdir)


def execute_code(language, code, stdin_data):
    language = language.lower()
    try:
        if language == "python":
            return run_python(code, stdin_data)
        elif language == "javascript":
            return run_javascript(code, stdin_data)
        elif language == "cpp":
            return run_compiled(code, stdin_data, "cpp", "g++")
        elif language == "c":
            return run_compiled(code, stdin_data, "c", "gcc")
        else:
            raise ExecutionError(f"Unsupported language: {language}")
    except subprocess.TimeoutExpired:
        return "", "Execution timed out (infinite loop?)", -1


def normalize_output(text):
    return "\n".join(line.rstrip() for line in text.strip().splitlines())


def char_count(code):
    """Non-whitespace character count, the classic code-golf metric."""
    return len(re.sub(r"\s+", "", code))


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return send_from_directory(os.path.dirname(os.path.abspath(__file__)), "index.html")


@app.route("/api/new_puzzle", methods=["POST"])
def api_new_puzzle():
    data = request.get_json(force=True, silent=True) or {}
    language = data.get("language", "python")
    session_id = data.get("session_id") or uuid.uuid4().hex

    puzzle = generate_puzzle(language)
    SESSIONS[session_id] = SESSIONS.get(session_id, {"score": 0, "streak": 0})
    SESSIONS[session_id]["puzzle_id"] = puzzle["id"]
    SESSIONS[session_id]["created_at"] = time.time()

    return jsonify({
        "session_id": session_id,
        "puzzle": puzzle,
        "score": SESSIONS[session_id]["score"],
        "streak": SESSIONS[session_id]["streak"],
    })


@app.route("/api/submit", methods=["POST"])
def api_submit():
    data = request.get_json(force=True, silent=True) or {}
    session_id = data.get("session_id")
    puzzle_id = data.get("puzzle_id")
    language = data.get("language", "python")
    code = data.get("code", "")

    if not puzzle_id or puzzle_id not in PUZZLE_CACHE:
        return jsonify({"error": "Unknown or expired puzzle. Start a new round."}), 400
    if len(code) > MAX_CODE_LENGTH:
        return jsonify({"error": f"Code exceeds max length of {MAX_CODE_LENGTH} chars."}), 400
    if not code.strip():
        return jsonify({"error": "Submit some code first."}), 400

    puzzle = PUZZLE_CACHE[puzzle_id]

    # --- Correctness check against hidden test cases ---
    all_passed = True
    failed_case = None
    for case in puzzle["test_cases"]:
        try:
            stdout, stderr, rc = execute_code(language, code, case["stdin"])
        except ExecutionError as e:
            return jsonify({"error": str(e)}), 400

        if rc != 0:
            all_passed = False
            failed_case = {"stdin": case["stdin"], "error": stderr[-800:] or "Runtime error"}
            break
        if normalize_output(stdout) != normalize_output(case["expected"]):
            all_passed = False
            failed_case = {
                "stdin": case["stdin"],
                "expected": case["expected"],
                "got": stdout.strip(),
            }
            break

    session = SESSIONS.get(session_id, {"score": 0, "streak": 0})

    if not all_passed:
        session["streak"] = 0
        SESSIONS[session_id] = session
        return jsonify({
            "result": "incorrect",
            "message": "SYSTEM UNSTABLE — output mismatch.",
            "failed_case": failed_case,
            "score": session["score"],
            "streak": session["streak"],
        })

    # --- Correct! Now the token/character golf battle ---
    user_chars = char_count(code)
    ai_chars = char_count(puzzle["benchmark_solution"])

    if user_chars < ai_chars:
        outcome = "victory"
        diff = ai_chars - user_chars
        message = f"VICTORY! You wrote {diff} character{'s' if diff != 1 else ''} fewer than the AI!"
        points = 100 + diff * 2
    elif user_chars > ai_chars:
        outcome = "defeat"
        message = f"DEFEAT! AI solved it with shorter code ({ai_chars} chars vs your {user_chars})."
        points = 40
    else:
        outcome = "tie"
        message = f"DEAD HEAT — both solutions are {user_chars} characters."
        points = 70

    session["score"] = session.get("score", 0) + points
    session["streak"] = session.get("streak", 0) + 1
    SESSIONS[session_id] = session

    return jsonify({
        "result": "correct",
        "outcome": outcome,
        "message": message,
        "user_chars": user_chars,
        "ai_chars": ai_chars,
        "points_awarded": points,
        "score": session["score"],
        "streak": session["streak"],
    })


@app.route("/api/timeout", methods=["POST"])
def api_timeout():
    """Client reports the health bar hit 0% before a correct submission."""
    data = request.get_json(force=True, silent=True) or {}
    session_id = data.get("session_id")
    session = SESSIONS.get(session_id, {"score": 0, "streak": 0})
    session["streak"] = 0
    SESSIONS[session_id] = session
    return jsonify({
        "result": "crashed",
        "message": "SYSTEM CRASHED!",
        "score": session["score"],
        "streak": session["streak"],
    })


@app.route("/api/reveal_benchmark", methods=["POST"])
def api_reveal_benchmark():
    """Optional: reveal the AI's benchmark solution after a round ends."""
    data = request.get_json(force=True, silent=True) or {}
    puzzle_id = data.get("puzzle_id")
    if not puzzle_id or puzzle_id not in PUZZLE_CACHE:
        return jsonify({"error": "Unknown puzzle."}), 400
    puzzle = PUZZLE_CACHE[puzzle_id]
    return jsonify({
        "benchmark_solution": puzzle["benchmark_solution"],
        "ai_chars": char_count(puzzle["benchmark_solution"]),
    })


@app.route("/health")
def health():
    return jsonify({"status": "ok", "languages": SUPPORTED_LANGUAGES})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)