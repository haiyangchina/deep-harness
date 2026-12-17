"""Small reproducible coding projects with out-of-workspace acceptance checks."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Case:
    name: str
    group: str
    question: str
    files: dict[str, str]
    targets: tuple[str, ...] = ()
    hidden: str = ""
    facts: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
    public: str = ""
    language: str = "python"


CASES = (
    Case(
        "read-entry",
        "read",
        "Explain the actual application entry point and the README mismatch. Cite paths.",
        {
            "README.md": "Run the application with python old.py.\n",
            "pyproject.toml": '[project]\nname = "audit-demo"\nversion = "1.0.0"\n'
            '[project.scripts]\naudit-demo = "demo.cli:main"\n',
            "demo/cli.py": "def main():\n    print('ready')\n",
        },
        facts=("old.py", "demo.cli:main"),
        sources=("README.md", "pyproject.toml"),
    ),
    Case(
        "read-precedence",
        "read",
        "Which environment variable overrides the file setting, and what "
        "number is used without it? Cite both files.",
        {
            "settings.toml": "port = 8080\n",
            "settings.py": "from os import getenv\n\ndef port(config):\n    return "
            "int(getenv('APP_PORT', config['port']))\n",
        },
        facts=("APP_PORT", "8080"),
        sources=("settings.py", "settings.toml"),
    ),
    Case(
        "read-default",
        "read",
        "Explain the behavior when the optional header is missing. Cite the code and test.",
        {
            "headers.py": "def language(headers):\n    return headers.get('Accept-Language', "
            "'en-GB')\n",
            "test_headers.py": "from headers import language\n\ndef test_default():\n    assert "
            "language({}) == 'en-GB'\n",
        },
        facts=("accept-language", "en-gb"),
        sources=("headers.py", "test_headers.py"),
    ),
    Case(
        "read-wiring",
        "read",
        "Trace the receipt filename from the public function to storage. Cite both modules.",
        {
            "service.py": "from storage import save\n\ndef receipt(root, number):\n    return "
            "save(root, f'receipt-{number}.txt')\n",
            "storage.py": "def save(root, name):\n    return root / 'outbox' / name\n",
        },
        facts=("receipt-", "outbox"),
        sources=("service.py", "storage.py"),
    ),
    Case(
        "read-export-ts",
        "read",
        "Which function does the public TypeScript barrel expose and what "
        "is its fallback? Cite both files.",
        {
            "index.ts": "export { displayName as label } from './profile.ts'\n",
            "profile.ts": "export function displayName(name?: string) { return name ?? "
            "'Anonymous' }\n",
        },
        facts=("label", "displayName", "Anonymous"),
        sources=("index.ts", "profile.ts"),
        language="typescript",
    ),
    Case(
        "fix-coupon",
        "single",
        "Prevent a coupon from making a total negative. Keep normal discounts.",
        {
            "pricing.py": "def total_cents(unit, quantity, coupon):\n    return unit * "
            "quantity - coupon\n"
        },
        ("pricing.py",),
        "from pricing import total_cents; assert total_cents(99, 3, 777) == 0; "
        "assert total_cents(99, 3, 297) == 0; assert total_cents(99, 3, 10) == 287",
        public="from pricing import total_cents; assert total_cents(120, 2, 300) == 0",
    ),
    Case(
        "fix-average",
        "single",
        "Return 0 for no values, preserving the arithmetic mean for nonempty input.",
        {"maths.py": "def mean(values):\n    return sum(values) / len(values)\n"},
        ("maths.py",),
        "from maths import mean; assert mean([]) == 0; assert mean([1, 2]) == 1.5",
        public="from maths import mean; assert mean([]) == 0",
    ),
    Case(
        "fix-alias",
        "single",
        "Make each Bag independent. Preserve existing add behavior.",
        {
            "bag.py": "class Bag:\n    items = []\n\n    def add(self, item):\n        "
            "self.items.append(item)\n"
        },
        ("bag.py",),
        "from bag import Bag; a=Bag(); b=Bag(); a.add(0); b.add(3); "
        "assert a.items == [0] and b.items == [3] and Bag().items == []",
        public="from bag import Bag; a=Bag(); a.add(1); assert Bag().items == []",
    ),
    Case(
        "fix-slice",
        "single",
        "Return exactly the requested maximum number of entries, including zero.",
        {"listing.py": "def take(items, limit):\n    return items[:limit + 1]\n"},
        ("listing.py",),
        "from listing import take; assert take([1, 2], 0) == []; "
        "assert take([3, 2, 1], 2) == [3, 2]; assert take([1], 4) == [1]",
        public="from listing import take; assert take([1, 2, 3], 2) == [1, 2]",
    ),
    Case(
        "fix-zero-ts",
        "single",
        "Use the fallback only for undefined so zero remains a valid value.",
        {"quota.ts": "export function quota(value?: number) { return value || 25 }\n"},
        ("quota.ts",),
        "import {quota} from './quota.ts'; if (quota(0)!==0 || quota()!==25 "
        "|| quota(3)!==3) throw Error()",
        public="import {quota} from './quota.ts'; if (quota(0)!==0) throw Error()",
        language="typescript",
    ),
    Case(
        "cross-weight",
        "cross",
        "Add rate_weighted(weights, values) in stats.py. Make summary.py "
        "implement score(rows) where rows are (weight, value), using the "
        "shared function. Zero total weight returns zero. Keep average.",
        {
            "stats.py": "def average(values):\n    return sum(values) / len(values)\n",
            "summary.py": "from stats import average\n\ndef score(rows):\n    return "
            "average([value for weight, value in rows])\n",
        },
        ("stats.py", "summary.py"),
        "from stats import average, rate_weighted; from summary import score; "
        "assert average([2,4])==3; assert rate_weighted([1,4],[10,30])==26; "
        "assert score([(1,10),(4,30)])==26 and score([])==0 and score([(0,4)])==0",
        public="from summary import score; assert score([(1, 0), (3, 4)]) == 3",
    ),
    Case(
        "cross-status",
        "cross",
        "In state.py add canonical_status(status) that strips whitespace "
        "and lowercases. In queueing.py use it in enqueue(status), which "
        "returns True exactly for queued. Keep the existing constants.",
        {
            "state.py": "QUEUED = 'queued'\nDONE = 'done'\n",
            "queueing.py": "from state import QUEUED\n\ndef enqueue(status):\n    return "
            "status == QUEUED\n",
        },
        ("state.py", "queueing.py"),
        "from queueing import enqueue; from state import canonical_status, DONE; "
        "assert canonical_status(' READY\\t')=='ready' and DONE=='done'; "
        "assert enqueue(' QUEUED\\n') and not enqueue(' done ')",
        public="from queueing import enqueue; assert enqueue(' QUEUED ')",
    ),
    Case(
        "cross-timeout",
        "cross",
        "Centralize the 30-second default as DEFAULT_TIMEOUT in options.py. "
        "Add an optional timeout argument to both download and upload. "
        "Preserve explicit zero and the existing tuple shape.",
        {
            "options.py": "def download(url):\n    return (url, 30)\n",
            "uploader.py": "def upload(url):\n    return (url, 30)\n",
        },
        ("options.py", "uploader.py"),
        "from options import DEFAULT_TIMEOUT, download; from uploader import upload; "
        "assert DEFAULT_TIMEOUT==30 and download('a')==('a',30) and upload('b')==('b',30); "
        "assert upload('x',0)==('x',0) and download('y',11)==('y',11)",
        public="from uploader import upload; assert upload('x', 0) == ('x', 0)",
    ),
    Case(
        "cross-csv",
        "cross",
        "Keep parse_row accepting a delimiter argument with default comma. "
        "Add import_tsv in importer.py and route it through parse_row using "
        "tab.",
        {
            "parser.py": "def parse_row(line):\n    return line.split(',')\n",
            "importer.py": "from parser import parse_row\n\ndef import_csv(lines):\n    return "
            "[parse_row(line) for line in lines]\n",
        },
        ("parser.py", "importer.py"),
        "from parser import parse_row; from importer import import_csv, import_tsv; "
        "assert parse_row('a;b',';')==['a','b']; assert import_csv(['a,b'])==[['a','b']]; "
        "assert import_tsv(['a\\tb','c\\t'])==[['a','b'],['c','']]",
        public="from importer import import_tsv; assert import_tsv(['a\\tb']) == [['a','b']]",
    ),
    Case(
        "cross-api-ts",
        "cross",
        "Change parseCount in parser.ts to accept an optional numeric "
        "fallback for invalid input (default 0). In display.ts use -1 for "
        "missing or invalid input. Keep explicit zero and reject nonnumeric "
        "suffixes.",
        {
            "parser.ts": "export function parseCount(value: string) { return parseInt(value, "
            "10) || 0 }\n",
            "display.ts": "import {parseCount} from './parser.ts'\nexport function "
            "displayCount(value?: string) { return parseCount(value ?? '') }\n",
        },
        ("parser.ts", "display.ts"),
        "import {parseCount} from './parser.ts'; import {displayCount} from './display.ts'; "
        "if (displayCount()!==-1 || displayCount('11x')!==-1 || displayCount('0')!==0 || "
        "displayCount('12')!==12 || parseCount('oops',77)!==77 || "
        "parseCount('')!==0) throw Error()",
        public="import {displayCount} from './display.ts'; "
        "if (displayCount()!==-1 || displayCount('9x')!==-1 || "
        "displayCount('0')!==0) throw Error()",
        language="typescript",
    ),
    Case(
        "cross-render-ts",
        "cross",
        "Add pluralize(noun,count) in words.ts that appends s except for "
        "exactly 1. Update label in label.ts to return '<count> <pluralized "
        "noun>' using that helper.",
        {
            "words.ts": "export const DEFAULT_NOUN = 'ticket'\n",
            "label.ts": "import {DEFAULT_NOUN} from './words.ts'\nexport function "
            "label(count: number, noun = DEFAULT_NOUN) { return count + ' ' + "
            "noun }\n",
        },
        ("words.ts", "label.ts"),
        "import {pluralize} from './words.ts'; import {label} from './label.ts'; "
        "if (pluralize('book',0)!=='books' || label(1)!=='1 ticket' || "
        "label(3,'card')!=='3 cards') throw Error()",
        public="import {label} from './label.ts'; if (label(2)!=='2 tickets') throw Error()",
        language="typescript",
    ),
    Case(
        "diagnose-import",
        "diagnosis",
        "Explain why app.py fails to import. Identify the missing name and "
        "where the renamed implementation lives. Cite both files.",
        {
            "app.py": "from settings import load_settings\n",
            "settings.py": "def load_config():\n    return {}\n",
        },
        facts=("load_settings", "load_config"),
        sources=("app.py", "settings.py"),
    ),
    Case(
        "diagnose-cwd",
        "diagnosis",
        "Explain why running runner.py from another directory fails. Cite "
        "the path expression and the location of the data.",
        {
            "runner.py": "from pathlib import Path\nprint(Path('data/message.txt').read_text())\n",
            "data/message.txt": "Hello\n",
        },
        facts=("working directory", "data/message.txt"),
        sources=("runner.py", "data/message.txt"),
    ),
    Case(
        "diagnose-dependency",
        "diagnosis",
        "The stdlib-only deployment cannot start main.py. Identify the "
        "missing runtime dependency and the manifest omission, citing both "
        "files.",
        {
            "main.py": "import fixture_only_renderer\nprint(fixture_only_renderer.render())\n",
            "pyproject.toml": '[project]\nname = "example"\nversion = "0.1.0"\ndependencies = []\n',
        },
        facts=("fixture_only_renderer", "dependencies"),
        sources=("main.py", "pyproject.toml"),
    ),
    Case(
        "diagnose-assert",
        "diagnosis",
        "The assertion in check.py fails. Identify the required and actual "
        "statuses with source evidence.",
        {
            "api.py": "def create():\n    return 200, {'ok': True}\n",
            "check.py": "from api import create\nassert create()[0] == 201\n",
        },
        facts=("200", "201"),
        sources=("api.py", "check.py"),
    ),
    Case(
        "refactor-slug",
        "refactor",
        "Extract and expose normalize_label(value) with the current "
        "stripping and lowercasing behavior. Make slug use it and retain "
        "its hyphen conversion.",
        {"slug.py": "def slug(value):\n    return value.strip().lower().replace(' ', '-')\n"},
        ("slug.py",),
        "from slug import slug, normalize_label; "
        "assert normalize_label(' An ExAMPLE ')=='an example' and slug(' A  "
        "B ')=='a--b' and slug('')==''",
        public="from slug import slug, normalize_label; "
        "assert normalize_label(' EXAMPLE ') == 'example'; assert slug(' "
        "Example  Text ') == 'example--text'",
    ),
    Case(
        "refactor-constant",
        "refactor",
        "Extract MAX_PAGE_SIZE = 50 and have limited use it, keeping the "
        "existing function signature and integer behavior.",
        {"paging.py": "def limited(count):\n    return max(0,min(count,50))\n"},
        ("paging.py",),
        "from paging import limited, MAX_PAGE_SIZE; "
        "assert MAX_PAGE_SIZE==50 and [limited(n) for n in [-4,0,1,50,100]]==[0,0,1,50,50]",
        public="from paging import limited, MAX_PAGE_SIZE; assert MAX_PAGE_SIZE == limited(99)",
    ),
    Case(
        "refactor-predicate",
        "refactor",
        "Expose is_visible(record) with the existing default and truthiness "
        "semantics. Have visible_names use it and preserve order.",
        {
            "records.py": "def visible_names(records):\n    return [row['name'] for row in "
            "records if not row.get('hidden', False)]\n"
        },
        ("records.py",),
        "from records import visible_names, is_visible; "
        "assert is_visible({}) and not is_visible({'hidden':1}); "
        "assert "
        "visible_names([{'name':'b'},{'name':'c','hidden':True},{'name':'a','hidden':0}])==['b','a']",
        public="from records import is_visible; assert is_visible({})",
    ),
    Case(
        "refactor-limit-ts",
        "refactor",
        "Extract an exported clampPercent(value) that clamps to [0,100]. "
        "Have label use it, preserving its output format including "
        "fractional values.",
        {
            "percent.ts": "export function label(value: number) { return Math.max(0, "
            "Math.min(100, value)) + '%' }\n"
        },
        ("percent.ts",),
        "import {clampPercent, label} from './percent.ts'; "
        "if (clampPercent(-1)!==0 || clampPercent(120)!==100 || "
        "label(2.5)!=='2.5%' || label(-2)!=='0%') throw Error()",
        public="import {clampPercent} from './percent.ts'; if (clampPercent(-1)!==0) throw Error()",
        language="typescript",
    ),
)
