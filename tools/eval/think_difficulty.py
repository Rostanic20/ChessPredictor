import argparse
import json
import math
import random
from collections import defaultdict, deque

import chess
import chess.pgn
import torch

from build_think_model import actual_seconds, as_clock_reads, fit_alpha, kind, ks_distance, normalized_log, quantile, QUANTILES, REFERENCE_BUDGET_S, budget_s
from think_time import clock_ms, phase, time_bucket

FEATURES = ["ponder", "entropy", "top", "played"]


def extract(args):
    from maia3.dataset import get_historical_tokens, tokenize_board
    from maia3.uci import Maia3UCIEngine, mirror_move, parse_args

    engine = Maia3UCIEngine(parse_args(["--model", "maia3-5m"]))
    engine.ensure_model_loaded()
    model, cfg, index = engine.model, engine.cfg, engine.all_moves_dict
    torch.set_num_threads(args.threads)
    rng = random.Random(5)
    batch, pending = [], []

    def flush(out):
        if not batch:
            return
        tokens = torch.stack([b[0] for b in batch])
        self_elo = torch.tensor([b[1] for b in batch])
        oppo_elo = torch.tensor([b[2] for b in batch])
        with torch.no_grad():
            logits, _, ponder = model(tokens, self_elo, oppo_elo)
        for row, legal, played, i in zip(pending, [b[3] for b in batch], [b[4] for b in batch], range(len(batch))):
            scores = logits[i, legal]
            probabilities = torch.softmax(scores, dim=0)
            row["ponder"] = float(ponder[i])
            row["entropy"] = float(-(probabilities * torch.log(probabilities + 1e-12)).sum())
            row["top"] = float(probabilities.max())
            row["played"] = float(probabilities[played])
            out.write(json.dumps(row) + "\n")
        batch.clear()
        pending.clear()

    with open(args.games, encoding="utf-8") as pgn, open(args.out, "w", encoding="utf-8") as out:
        game_index = 0
        while True:
            game = chess.pgn.read_game(pgn)
            if game is None:
                break
            game_index += 1
            parts = game.headers.get("TimeControl", "-").split("+")
            if len(parts) != 2:
                continue
            base, increment = int(parts[0]), int(parts[1])
            ratings = {chess.WHITE: int(game.headers["WhiteElo"]), chess.BLACK: int(game.headers["BlackElo"])}
            last_clock = {chess.WHITE: base * 1000, chess.BLACK: base * 1000}
            board = game.board()
            history = deque([tokenize_board(board)], maxlen=cfg.history)
            previous_capture_square = None
            for ply, node in enumerate(game.mainline()):
                mover = board.turn
                after = clock_ms(node.comment)
                if after is None:
                    break
                before = last_clock[mover]
                move = node.move
                is_capture = board.is_capture(move)
                if ply >= 2 and rng.random() < args.sample:
                    legal_uci = [m.uci() for m in board.legal_moves]
                    keys = [mirror_move(u) if mover == chess.BLACK else u for u in legal_uci]
                    legal = torch.tensor([index[k] for k in keys])
                    batch.append((
                        get_historical_tokens(history, cfg, 0.0, 0.0, 0.0, 0.0),
                        ratings[mover], ratings[not mover], legal, legal_uci.index(move.uci()),
                    ))
                    pending.append({
                        "game": game_index,
                        "think_ms": max(0, before + increment * 1000 - after),
                        "base": base, "inc": increment, "ply": ply,
                        "phase": phase(ply, board),
                        "legal": len(legal_uci),
                        "in_check": board.is_check(),
                        "recapture": is_capture and move.to_square == previous_capture_square,
                        "time_left": time_bucket(before / (base * 1000)),
                    })
                    if len(batch) >= args.batch:
                        flush(out)
                previous_capture_square = move.to_square if is_capture else None
                last_clock[mover] = after
                board.push(move)
                history.append(tokenize_board(board))
            if game_index % 1000 == 0:
                print(f"{game_index} games", flush=True)
        flush(out)


def ranks(values):
    order = sorted(range(len(values)), key=lambda i: values[i])
    result = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            result[order[k]] = (i + j) / 2
        i = j + 1
    return result


def spearman(xs, ys):
    rx, ry = ranks(xs), ranks(ys)
    n = len(xs)
    mx, my = sum(rx) / n, sum(ry) / n
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    var = math.sqrt(sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry))
    return cov / var if var else 0.0


def cell(row):
    return row["phase"], row["time_left"], kind(row)


def build(rows, alpha, rng, key):
    cells = defaultdict(list)
    for row in rows:
        cells[key(row)].append(normalized_log(row, alpha, rng))
    table = {}
    for k, logs in cells.items():
        if len(logs) >= 200:
            logs.sort()
            table[k] = [quantile(logs, q) for q in QUANTILES]
    return table


def sample(table, row, alpha, rng, key):
    q = table.get(key(row))
    if q is None:
        return None
    u = rng.random() * (len(q) + 1) - 0.5
    position = min(max(u, 0), len(q) - 1)
    low = int(position)
    high = min(low + 1, len(q) - 1)
    log_seconds = q[low] + (q[high] - q[low]) * (position - low)
    return math.exp(log_seconds + alpha * math.log(budget_s(row) / REFERENCE_BUDGET_S))


def ks_against(test, table, alpha, rng, key):
    human, model = [], []
    for row in test:
        seconds = sample(table, row, alpha, rng, key)
        if seconds is not None:
            human.append(round(row["think_ms"] / 1000))
            model.append(as_clock_reads(seconds, rng))
    return ks_distance(human, model) if human else float("nan"), len(human)


def analyse(args):
    rows = [json.loads(line) for line in open(args.out, encoding="utf-8")]
    games = sorted({row["game"] for row in rows})
    cut = games[int(len(games) * 0.8)]
    train = [row for row in rows if row["game"] < cut]
    test = [row for row in rows if row["game"] >= cut]
    rng = random.Random(11)
    alpha = fit_alpha(train)
    print(f"{len(rows)} moves, train {len(train)}, test {len(test)}, alpha {alpha:.3f}")

    print("\nwithin-cell Spearman correlation with log think time (train, cells with >= 300 moves)")
    by_cell = defaultdict(list)
    for row in train:
        by_cell[(row["base"], row["inc"]) + cell(row)].append(row)
    for feature in FEATURES + ["legal"]:
        total, weight = 0.0, 0
        for members in by_cell.values():
            if len(members) >= 300:
                rho = spearman([r[feature] for r in members], [r["think_ms"] for r in members])
                total += rho * len(members)
                weight += len(members)
        print(f"  {feature:8s} rho {total / weight:+.3f}")

    baseline = build(train, alpha, rng, cell)

    def bucketer(feature, count):
        values = sorted(r[feature] for r in train)
        cuts = [values[len(values) * i // count] for i in range(1, count)]
        return lambda row: sum(row[feature] >= c for c in cuts), cuts

    def evaluate(name, bucket, groups, label=None):
        keyed = lambda row: cell(row) + (bucket(row),)
        aware = build(train, alpha, rng, keyed)
        print(f"\n{name}: KS on held-out moves, current table / difficulty-aware table")
        worst_base = worst_aware = 0.0
        for group in groups:
            subset = [r for r in test if (label or bucket)(r) == group]
            ks_base, n = ks_against(subset, baseline, alpha, rng, cell)
            ks_aware, _ = ks_against(subset, aware, alpha, rng, keyed)
            worst_base, worst_aware = max(worst_base, ks_base), max(worst_aware, ks_aware)
            print(f"  group {group} n={n:6d}  {ks_base:.3f} / {ks_aware:.3f}")
        ks_base, n = ks_against(test, baseline, alpha, rng, cell)
        ks_aware, _ = ks_against(test, aware, alpha, rng, keyed)
        print(f"  all     n={n:6d}  {ks_base:.3f} / {ks_aware:.3f}   worst group {worst_base:.3f} / {worst_aware:.3f}")

    for feature in FEATURES:
        bucket, _ = bucketer(feature, 3)
        evaluate(f"{feature} thirds", bucket, range(3))
    played5, cuts5 = bucketer("played", 5)
    print(f"\nplayed quintile cuts {[round(c, 4) for c in cuts5]}")
    evaluate("played fifths", played5, range(5))
    played3, cuts3 = bucketer("played", 3)
    print(f"played tercile cuts {[round(c, 4) for c in cuts3]}")
    evaluate("played fifths, judged by thirds", played5, range(3), label=played3)
    entropy3, _ = bucketer("entropy", 3)
    both = lambda row: played3(row) * 3 + entropy3(row)
    evaluate("played x entropy, judged by played thirds", both, range(3), label=played3)
    evaluate("played x entropy, judged by entropy thirds", both, range(3), label=entropy3)


TIME_LEFT_NAMES = {">=75%": "PLENTY", "50-75%": "MOST", "25-50%": "HALF", "10-25%": "LOW", "<10%": "CRITICAL"}


def write_kotlin(args):
    rows = [json.loads(line) for line in open(args.out, encoding="utf-8")]
    rng = random.Random(13)

    def cuts(feature):
        values = sorted(r[feature] for r in rows)
        return [values[len(values) * i // 3] for i in (1, 2)]

    played_cuts, entropy_cuts = cuts("played"), cuts("entropy")
    level = lambda value, c: sum(value >= x for x in c)
    key = lambda row: cell(row) + (level(row["played"], played_cuts) * 3 + level(row["entropy"], entropy_cuts),)
    table = build(rows, args.alpha, rng, key)
    with open(args.kotlin_out, "w", encoding="utf-8", newline="\n") as out:
        out.write("package com.chesspredictor.domain.humanlike\n\n")
        out.write("internal object ThinkDifficultyTable {\n")
        out.write(f"    val PLAYED_CUTS = doubleArrayOf({', '.join(f'{c:.4f}' for c in played_cuts)})\n")
        out.write(f"    val ENTROPY_CUTS = doubleArrayOf({', '.join(f'{c:.4f}' for c in entropy_cuts)})\n\n")
        out.write("    val logSecondQuantiles: Map<DifficultyCell, DoubleArray> by lazy {\n")
        out.write("        encoded.mapValues { (_, values) -> values.split(',').map { it.toDouble() }.toDoubleArray() }\n")
        out.write("    }\n\n")
        out.write("    private val encoded: Map<DifficultyCell, String> = mapOf(\n")
        entries = []
        for (phase_name, left, move_kind, bucket), quantiles in sorted(table.items()):
            entries.append(
                f"        DifficultyCell(ThinkCell(GamePhase.{phase_name.upper()}, TimeLeft.{TIME_LEFT_NAMES[left]}, "
                f"MoveKind.{move_kind.upper()}), {bucket}) to\n"
                f"            \"{','.join(f'{q:.3f}' for q in quantiles)}\""
            )
        out.write(",\n".join(entries))
        out.write("\n    )\n}\n")
    print(f"wrote {len(table)} cells, played cuts {played_cuts}, entropy cuts {entropy_cuts}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--kotlin-out")
    parser.add_argument("--alpha", type=float, default=0.7387)
    parser.add_argument("--games", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--sample", type=float, default=0.25)
    parser.add_argument("--batch", type=int, default=512)
    parser.add_argument("--threads", type=int, default=16)
    parser.add_argument("--analyse-only", action="store_true")
    args = parser.parse_args()
    if not args.analyse_only:
        extract(args)
    if args.kotlin_out:
        write_kotlin(args)
    else:
        analyse(args)


if __name__ == "__main__":
    main()
