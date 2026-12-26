"""Paired comparison of two run folders. Usage: compare.py <runs A> <runs B>"""
import glob, json, random, sys
def load(d): return {r["id"]: r for r in (json.load(open(f, encoding="utf8")) for f in glob.glob(d + "/*.json"))}
A, B = load(sys.argv[1]), load(sys.argv[2]); ids = sorted(set(A) & set(B)); n = len(ids); rng = random.Random(1)
print("paired questions", n)
for k in ("score", "correct", "complete", "recall20_cited", "recall_seen"):
    d = [100 * (B[i][k] - A[i][k]) for i in ids]
    b = sorted(sum(rng.choices(d, k=n)) / n for _ in range(5000))
    print(f"{k:15} A {100*sum(A[i][k] for i in ids)/n:5.1f}  B {100*sum(B[i][k] for i in ids)/n:5.1f}  diff {sum(d)/n:+5.1f} [{b[125]:+.1f}, {b[4874]:+.1f}]")
print("B better/worse/same", *[sum(f(B[i]["score"] - A[i]["score"]) for i in ids) for f in (lambda x: x > 0, lambda x: x < 0, lambda x: x == 0)])
full = [i for i in ids if B[i]["recall_seen"] == 1]
for name, s in (("B saw all evidence", full), ("B missed some", [i for i in ids if i not in set(full)])):
    print(f"{name}: {len(s)} questions, B score {100*sum(B[i]['score'] for i in s)/max(1,len(s)):.1f}")
c = sorted(B[i]["run"]["cost_usd"] or 0 for i in ids); print("B cost mean %.4f median %.4f max %.3f total %.2f" % (sum(c)/n, c[n//2], c[-1], sum(c)))
