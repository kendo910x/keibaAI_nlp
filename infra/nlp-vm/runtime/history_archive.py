"""Match one snapshot of saved netkeiba news against the historical JRA roster."""

import argparse
from collections import deque
import gzip
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from unicodedata import normalize

from corpus import connect


class HorseNames:
    def __init__(self, names):
        self.edges = [{}]
        self.fail = [0]
        self.ends = [[]]
        for name in names:
            node = 0
            for ch in normalize("NFKC", name):
                if ch not in self.edges[node]:
                    self.edges[node][ch] = len(self.edges)
                    self.edges.append({})
                    self.fail.append(0)
                    self.ends.append([])
                node = self.edges[node][ch]
            self.ends[node].append(name)
        queue = deque(self.edges[0].values())
        while queue:
            node = queue.popleft()
            for ch, child in self.edges[node].items():
                queue.append(child)
                suffix = self.fail[node]
                while suffix and ch not in self.edges[suffix]:
                    suffix = self.fail[suffix]
                self.fail[child] = self.edges[suffix].get(ch, 0)
                self.ends[child].extend(self.ends[self.fail[child]])

    def matches(self, text):
        found = set()
        node = 0
        for ch in normalize("NFKC", text):
            while node and ch not in self.edges[node]:
                node = self.fail[node]
            node = self.edges[node].get(ch, 0)
            if self.ends[node]:
                found.update(self.ends[node])
        return found


def scan(plan_id, destination):
    with connect() as c:
        c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        snapshot = c.execute("SELECT transaction_timestamp() AS at").fetchone()["at"]
        roster = c.execute("""SELECT DISTINCT w.target->>'horse_id' AS id, w.target->>'name' AS name
            FROM work_items w JOIN plans p ON p.id=w.plan_id
            WHERE p.id=%s AND p.kind='history' AND p.input->>'roster'='history-jra'
            AND w.target->>'type'='horse' AND w.target ? 'horse_id' ORDER BY id""", (plan_id,)).fetchall()
        if not roster:
            raise ValueError("Empty historical roster")
        versions = {row["name"]: [] for row in roster}
        names = HorseNames(versions)
        scanned = 0
        with c.cursor(name="netkeiba_archive_snapshot") as cursor:
            cursor.itersize = 400
            cursor.execute("SELECT id,title,body FROM versions WHERE host='news.netkeiba.com' ORDER BY id")
            for row in cursor:
                scanned += 1
                for name in names.matches(row["title"] + "\n" + row["body"]):
                    versions[name].append(row["id"])
    summary = dict(plan_id=plan_id, snapshot=snapshot.isoformat(), horses=len(roster), versions=scanned,
                   matched_horses=sum(bool(versions[row["name"]]) for row in roster))
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, delete=False) as temp:
        stage = Path(temp.name)
    try:
        with gzip.open(stage, "wt", encoding="utf-8") as out:
            out.write(json.dumps(summary) + "\n")
            for row in roster:
                out.write(json.dumps({**row, "versions": versions[row["name"]]}, ensure_ascii=False) + "\n")
        stage.replace(destination)
    finally:
        stage.unlink(missing_ok=True)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan_id")
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    print(json.dumps(scan(args.plan_id, args.destination)))
