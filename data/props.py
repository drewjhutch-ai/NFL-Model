"""Player-prop projections as distributions, not point numbers.

A 62-yard projection isn't a bet — P(over 54.5) is. This turns each player's
matchup-adjusted projected mean into an over/under probability by modeling the
stat's game-to-game spread: yards are wide (a normal around the mean with a
stat-specific spread), touchdowns are rare events (Poisson). Feed it a line and
it returns the probability and a fair price; with no line it just projects.

Means come from data.players.project (usage × matchup). Game script and pace from
the Matchups sim can scale volume before we compute the distribution.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

import config
from data import betengine, distributions as _dist, players, prop_market, reconcile

# Coefficient of variation (sd / mean) for a single game, by stat. Rough but
# grounded: yardage is high-variance, volume counts less so, passing yards tight.
_CV = {
    "Rec yds": 0.62, "Rush yds": 0.58, "Pass yds": 0.24,
    "Rec": 0.42, "Targets": 0.34, "Carries": 0.30,
}
_POISSON = {"Pass TD"}
# Integer-count props: modeled discretely (negative binomial), not as continuous
# yards — the half-point line (2.5) is what matters and counts are over-dispersed.
_COUNT = {"Rec", "Targets", "Carries"}
# Counts are at least mildly boom/bust; floor their variance a touch above the
# Poisson var=mean so a heavy-usage receiver's spread isn't understated.
_COUNT_MIN_OVERDISP = 1.15
# The props worth surfacing, in display order.
PROP_STATS = ["Pass yds", "Pass TD", "Rush yds", "Carries", "Rec yds", "Rec", "Targets"]


def over_prob(mean: float, line: float, stat: str) -> float:
    """P(stat > line) for a projected ``mean``, modeled by the stat's true shape.

    * Touchdowns  → Poisson (rare integer events).
    * Receptions / targets / carries → negative binomial (over-dispersed integer
      counts; respects the half-point line and boom/bust variance).
    * Yards (rec / rush / pass) → right-skewed Gamma centered on the projection
      as its median, so it's non-negative, has a realistic long tail, and never
      flips the over/under sign relative to the projection.
    """
    if pd.isna(mean) or pd.isna(line) or mean <= 0:
        return np.nan
    if stat in _POISSON:                       # touchdowns
        return float(_dist.poisson_sf(math.floor(line), float(mean)))
    cv = _CV.get(stat, 0.45)
    if stat in _COUNT:                          # receptions / targets / carries
        var = max((mean * cv) ** 2, mean * _COUNT_MIN_OVERDISP)
        return float(_dist.nbinom_sf(math.floor(line), float(mean), float(var)))
    # yards — median-centered Gamma (right-skewed, non-negative)
    return float(_dist.gamma_sf_median(float(line), float(mean), cv))


def project_player(player: pd.Series, opp: str, deff: pd.DataFrame, dvp: dict,
                   script: float = 0.0, cov: pd.DataFrame | None = None,
                   align: str | None = None) -> dict:
    """Matchup-adjusted projected means, optionally nudged by game script.

    ``script`` is the team's projected margin (+ = favored). A favored team runs
    more late (bump carries, trim pass volume); an underdog throws more.
    ``cov`` is Sharp's coverage-by-position frame, blended into the receiving matchup;
    ``align`` ("outside"/"slot") picks the alignment-specific coverage rank.
    """
    proj = players.project(player, opp, deff, dvp, cov, align)
    if script and proj:
        pass_bump = 1 - min(max(script, -14), 14) / 100.0   # dog throws more
        rush_bump = 1 + min(max(script, -14), 14) / 120.0   # favorite runs more
        for k in ("Pass yds", "Rec yds", "Rec", "Targets"):
            if k in proj:
                proj[k] *= pass_bump
        for k in ("Rush yds", "Carries"):
            if k in proj:
                proj[k] *= rush_bump
    _ngs_nudge(player, proj)
    return proj


def _ngs_nudge(player: pd.Series, proj: dict) -> None:
    """Refine receiving/passing projections by NGS playmaking (capped ±4%).

    A receiver who separates and beats YAC expectation clears his yardage line
    more often; a QB with positive CPOE sustains yardage. Deliberately small — it
    sharpens the projection, never overrides the matchup and volume.
    """
    if not proj:
        return
    yac = player.get("yac_oe") if hasattr(player, "get") else None
    sep = player.get("sep") if hasattr(player, "get") else None
    rec_factor = 1.0
    if pd.notna(yac):
        rec_factor += max(-0.03, min(0.03, float(yac) / 100.0))   # yac_oe is in yards
    if pd.notna(sep):
        rec_factor += max(-0.01, min(0.01, (float(sep) - 3.0) / 100.0))  # ~3 yd avg sep
    rec_factor = max(0.96, min(1.04, rec_factor))
    for k in ("Rec yds", "Rec"):
        if k in proj:
            proj[k] *= rec_factor
    cpoe = player.get("cpoe") if hasattr(player, "get") else None
    if pd.notna(cpoe) and "Pass yds" in proj:
        proj["Pass yds"] *= max(0.96, min(1.04, 1.0 + float(cpoe) / 200.0))  # cpoe in pct pts


# raw-stat column behind each display stat, and the minimum volume worth a pick
_RAW = {"Pass yds": "passing_yards", "Pass TD": "passing_tds", "Rush yds": "rushing_yards",
        "Carries": "carries", "Rec yds": "receiving_yards", "Rec": "receptions", "Targets": "targets"}
_MIN_VOL = {"Pass yds": 150, "Pass TD": 0.8, "Rush yds": 25, "Carries": 6,
            "Rec yds": 25, "Rec": 2.0, "Targets": 3.0}


def _matchup_note(pos: str, stat: str, opp: str, deff, dvp) -> tuple[str, int | None]:
    """A human matchup reason + the opponent's rank for that facet (1=tough,32=soft)."""
    from data.profiles import _ordinal
    rank = None
    if stat in ("Rec yds", "Rec", "Targets") and pos in dvp:
        d = dvp.get(pos)
        rank = int(d.loc[opp, "def_rank"]) if d is not None and opp in d.index and pd.notna(d.loc[opp, "def_rank"]) else None
        desc = f"vs {pos}s"
    elif stat in ("Rush yds", "Carries"):
        rank = int(deff.loc[opp, "rush_epa_rank"]) if opp in deff.index else None
        desc = "vs the run"
    else:
        rank = int(deff.loc[opp, "pass_epa_rank"]) if opp in deff.index else None
        desc = "vs the pass"
    if rank is None:
        return f"{opp} {desc}", None
    softness = "soft" if rank >= 22 else ("tough" if rank <= 11 else "average")
    return f"{opp} {_ordinal(rank)} {desc} ({softness})", rank


def _prop_confidence(p_side: float, delta: float, volume: float, vol_ref: float,
                     games_played: int) -> float:
    """0–100 for a prop lean: decisiveness × matchup swing × volume, damped by sample."""
    decisiveness = min(abs(p_side - 0.5) * 2, 1.0)
    swing = min(abs(delta) / 0.18, 1.0)
    vol = min(volume / vol_ref, 1.0) if vol_ref else 0.5
    core = 0.5 * decisiveness + 0.3 * swing + 0.2 * vol
    sample = 0.6 if games_played <= 0 else min(games_played / 6.0, 1.0)
    return round(100 * core * sample, 1)


# deepest depth-chart rank per position still worth a prop (WR1-3, RB1-2, TE1-2, QB1)
_MAX_DEPTH = {"WR": 3, "RB": 2, "TE": 2, "QB": 1, "FB": 1}


def _starter_qb_ids(stats: pd.DataFrame) -> dict:
    """team -> player_id of the starting QB (depth-chart QB1, else most attempts).

    Backups with garbage-time or prior-season attempts otherwise leak passing
    props priced at their own tiny average — a number no book would ever post.
    """
    if stats is None or stats.empty or "pos" not in stats.columns:
        return {}
    qbs = stats[stats["pos"] == "QB"]
    out = {}
    for team, g in qbs.groupby("team"):
        pick = None
        if "depth_rank" in g.columns:
            dr = pd.to_numeric(g["depth_rank"], errors="coerce")
            if dr.notna().any():
                pick = dr.idxmin()
        if pick is None and "attempts" in g.columns and g["attempts"].fillna(0).max() > 0:
            pick = g["attempts"].fillna(0).idxmax()
        out[team] = pick if pick is not None else g.index[0]
    return out


def _is_startable(pl, starter_qb_id) -> bool:
    """True if this player is a credible prop subject (a starter/rotational role).

    QBs must be the team's starter; other positions can't be buried on the depth
    chart. When depth data is absent we don't over-filter — volume thresholds
    downstream still apply.
    """
    pos = str(pl.get("pos", ""))
    if pos == "QB":
        return pl.name == starter_qb_id
    dr = pl.get("depth_rank")
    if pd.notna(dr) and pos in _MAX_DEPTH and float(dr) > _MAX_DEPTH[pos]:
        return False
    return True


_PROP_MEMO: dict = {}


def auto_prop_picks(stats: pd.DataFrame, off, deff, extras: dict, games: pd.DataFrame,
                    per_team: int = 5, games_played: int = 0,
                    prop_lines: pd.DataFrame | None = None) -> pd.DataFrame:
    """Auto-surface the strongest player-prop leans for a slate.

    For each game we project every featured skill player against the opponent and
    game script, reconcile the set so the players add up to the game (data.reconcile),
    then score each prop. When ``prop_lines`` (from The Odds API) are supplied the
    prop is scored at the **book's actual line**, its price is **de-vigged** into a
    market probability, our number is **blended** toward it, and edge is measured vs
    that market — exactly as sides are. Without a feed it falls back to the player's
    season baseline as the line (a projection-vs-norm lean). Returns a ranked frame.

    Memoized per build + slate: it's deterministic given the frames and games, and
    several tabs request the same slate's leans on every Streamlit rerun. Keying on
    the frame object ids invalidates automatically when build_frames refreshes.
    """
    from data import betting, players as P
    if stats is None or stats.empty or games is None or games.empty:
        return pd.DataFrame()
    try:
        _gids = tuple(games["game_id"]) if "game_id" in games.columns else \
            tuple(zip(games["away_team"], games["home_team"]))
    except Exception:  # noqa: BLE001
        _gids = None
    # Default to the most recently banked REAL book lines when a live pull wasn't
    # passed, so props are priced against numbers the books actually hung instead of
    # each player's season average (which invents lines and fake edges).
    if prop_lines is None or getattr(prop_lines, "empty", True):
        from data import prop_history
        prop_lines = prop_history.latest_lines(config.CURRENT_SEASON)
    _key = (id(stats), id(off), id(deff), id(extras), _gids, per_team, games_played,
            id(prop_lines))
    if _gids is not None and _key in _PROP_MEMO:
        return _PROP_MEMO[_key]
    prop_index = prop_market.index_lines(prop_lines)
    dvp = extras.get("dvp", {})
    st_ppg, qb = extras.get("st_ppg"), extras.get("qb_value")
    slot_map = extras.get("slot_rates") or {}
    from data import sharp_value
    cov = sharp_value.coverage_by_position(extras.get("sharp") or {})

    def _align(pl) -> str | None:
        """Receiver alignment for the coverage matchup: slot ≥55% slot snaps, else outside."""
        if str(pl.get("pos", "")) != "WR":
            return None
        sp = slot_map.get(str(pl.get("name", "")).lower())
        if sp is None:
            return None
        return "slot" if float(sp) >= 55 else "outside"
    rows = []
    starter_qbs = _starter_qb_ids(stats)
    from data.weather import weather_effects
    for _, g in games.iterrows():
        home, away = g["home_team"], g["away_team"]
        margin = betting.project_margin(off, deff, home, away, st_ppg, qb)
        total = betting.project_total(off, deff, home, away, extras.get("pace"), extras.get("league_ppg"))
        wx = weather_effects(g)   # wind suppresses passing, tilts to the run
        for team, opp, is_home in ((away, home, False), (home, away, True)):
            script = 0.0 if pd.isna(margin) else float(margin if is_home else -margin)
            # team implied points from the game number -> the top-down anchor
            implied_pts = None
            if pd.notna(total) and pd.notna(margin):
                implied_pts = (float(total) + script) / 2.0
            tp = P.team_players(stats, team).head(per_team)

            # pass 1 — project every credible player on the team
            team_projs: list[tuple] = []
            for _, pl in tp.iterrows():
                if not pl.get("active", True):
                    continue   # departed (off the roster) or ruled out (Out/IR/PUP)
                if not _is_startable(pl, starter_qbs.get(team)):
                    continue   # no backup-QB / deep-bench props at made-up lines
                proj = project_player(pl, opp, deff, dvp, script=script, cov=cov,
                                      align=_align(pl))
                if wx.get("pass_factor", 1.0) != 1.0:
                    for k in ("Pass yds", "Rec yds", "Rec", "Targets"):
                        if k in proj:
                            proj[k] *= wx["pass_factor"]
                    for k in ("Rush yds", "Carries"):
                        if k in proj:
                            proj[k] *= wx["rush_factor"]
                team_projs.append((pl, proj))

            # reconcile the set: players must add up to the QB's passing and to the
            # game total (in place; clamped so it only corrects gross divergence).
            reconcile.reconcile_team(team_projs, qb_id=starter_qbs.get(team),
                                     implied_points=implied_pts)

            # pass 2 — score each prop, at the book line + de-vigged market when we
            # have one, otherwise at the player's season baseline.
            for pl, proj in team_projs:
                for stat, mean in proj.items():
                    # TD/count props need a real half-point line (0.5/1.5) to read
                    # sensibly — leave those to the finder, not the auto board.
                    if stat in _POISSON:
                        continue
                    raw = _RAW.get(stat)
                    base = pl.get(raw, 0) if raw else 0
                    if raw is None or base < _MIN_VOL.get(stat, 0):
                        continue
                    info = prop_market.lookup(prop_index, pl.get("name"), stat)
                    has_line = bool(info and info.get("line") is not None)
                    line = float(info["line"]) if has_line else float(base)
                    market_p = info.get("market_p") if has_line else float("nan")
                    p_over = over_prob(mean, line, stat)
                    if pd.isna(p_over):
                        continue
                    # blend our number toward the market's, exactly as sides do
                    p_used = prop_market.blend(p_over, market_p) \
                        if (has_line and pd.notna(market_p)) else p_over
                    side, p_side = ("Over", p_used) if p_used >= 0.5 else ("Under", 1 - p_used)
                    # edge vs the de-vigged market price (the real edge, not vs a norm)
                    edge = float("nan")
                    mkt_side = float("nan")
                    if has_line and pd.notna(market_p):
                        mkt_side = market_p if side == "Over" else 1 - market_p
                        edge = p_side - mkt_side
                    delta = (mean - line) / line if line else 0.0
                    note, rank = _matchup_note(pl.get("pos", ""), stat, opp, deff, dvp)
                    vol_ref = {"Rec yds": 90, "Rush yds": 90, "Pass yds": 280, "Rec": 7,
                               "Targets": 9, "Carries": 18, "Pass TD": 2}.get(stat, 10)
                    if has_line and pd.notna(edge):
                        # rank market plays by edge decisiveness, damped by sample
                        conf = betengine.confidence(p_side, edge, games_played)
                    else:
                        conf = _prop_confidence(p_side, delta, base, vol_ref, games_played)
                    rows.append({
                        "Player": pl.get("name"), "Pos": pl.get("pos"), "Team": team,
                        "Game": f"{away} @ {home}", "Stat": stat, "Side": side,
                        "Projection": round(mean, 1), "Line": round(line, 1),
                        "Baseline": round(float(base), 1),
                        "Hit%": round(p_side * 100),
                        "Mkt%": round(mkt_side * 100) if pd.notna(mkt_side) else None,
                        "Edge%": round(edge * 100, 1) if pd.notna(edge) else None,
                        "Matchup": note, "conf": conf,
                        "_delta": abs(delta), "_has_line": has_line,
                        "_over_odds": info.get("over_odds") if has_line else None,
                        "_under_odds": info.get("under_odds") if has_line else None,
                        "_market_p": market_p if has_line else None,
                        # raw model vs de-vigged market prob for the CHOSEN side —
                        # stored so the loop can grade/tune the prop blend later.
                        "_model_side_p": (p_over if side == "Over" else 1 - p_over),
                        "_market_side_p": mkt_side if pd.notna(mkt_side) else None,
                    })
    if not rows:
        out = pd.DataFrame()
    else:
        out = pd.DataFrame(rows).sort_values("conf", ascending=False).reset_index(drop=True)
    if _gids is not None:
        if len(_PROP_MEMO) > 400:
            _PROP_MEMO.clear()
        _PROP_MEMO[_key] = out
    return out


def prop_bets_for_games(off, deff, extras: dict, games: pd.DataFrame,
                        games_played: int = 0,
                        prop_lines: pd.DataFrame | None = None) -> list[dict]:
    """One call → Bet-Engine rows for every prop lean across ``games``.

    The single entry point every betting surface uses so player props compete on
    the same board as spread/total/ML — edge boards, parlays, game breakdowns,
    Game Bets, and Picks all draw from this. Pass ``prop_lines`` (The Odds API) to
    price props against real book numbers instead of season baselines.
    """
    stats = extras.get("players")
    if stats is None or stats.empty or games is None or games.empty:
        return []
    leans = auto_prop_picks(stats, off, deff, extras, games,
                            games_played=games_played, prop_lines=prop_lines)
    return leans_to_bets(leans, games_played)


def leans_to_bets(leans: pd.DataFrame, games_played: int = 0) -> list[dict]:
    """Convert auto prop leans into Bet-Engine rows so props compete on the board.

    Only props carrying a REAL book line reach the bet board: priced at that line
    and the best available price each way, with the de-vigged market probability as
    the no-vig reference so edge is value versus the true number. Props with no
    posted line are skipped here — a projection beating a player's season average
    isn't a bet at a line that exists, and emitting those produced "picks" at numbers
    no book hung and fake edges. They still surface as projection leans in the
    Players tab. ``corr_group`` is the game, so same-game correlation holds in parlays.
    """
    if leans is None or leans.empty:
        return []
    out = []
    for _, r in leans.iterrows():
        if not r.get("_has_line"):
            continue                     # no real line → not a bet, keep it off the board
        p = r["Hit%"] / 100.0
        side = r.get("Side")
        line = r.get("Line", r.get("Baseline"))
        sel = f"{r['Player']} {r['Stat']} {side} {line:g}"
        odds = r.get("_over_odds") if side == "Over" else r.get("_under_odds")
        other = r.get("_under_odds") if side == "Over" else r.get("_over_odds")
        odds = odds if odds is not None and pd.notna(odds) else -110
        other = other if other is not None and pd.notna(other) else -110
        rationale = f"Proj {r['Projection']:g} vs line {line:g} · {r['Matchup']}"
        out.append(betengine._bet(
            r["Game"], r["Game"], "Player prop", sel, p, odds, other,
            corr_group=r["Game"], games_played=games_played, rationale=rationale,
            team=r.get("Team"), ou=1 if side == "Over" else -1,
            pos=r.get("Pos"), stat=r.get("Stat"), player=r.get("Player")))
    return out


def prop_bets(player: pd.Series, proj: dict, game_id: str, game: str, opp: str,
              lines: dict | None = None, games_played: int = 0) -> list[dict]:
    """Turn a player's projections into Bet-Engine rows (edge needs a line).

    ``lines``: {stat: line}. For each stat with a line, the over/under side the
    model prefers becomes a bet at -110 both ways. Without a line, nothing is
    emitted (a projection isn't a bet).
    """
    if not proj or not lines:
        return []
    out = []
    name = player.get("name", "?")
    for stat, line in lines.items():
        mean = proj.get(stat)
        if mean is None or pd.isna(mean) or line is None or pd.isna(line):
            continue
        p_over = over_prob(mean, float(line), stat)
        if pd.isna(p_over):
            continue
        if p_over >= 0.5:
            sel, p, side = f"{name} {stat} Over {line:g}", p_over, "Over"
        else:
            sel, p, side = f"{name} {stat} Under {line:g}", 1 - p_over, "Under"
        out.append(betengine._bet(
            game_id, game, "Player prop", sel, p, -110, -110, game_id, games_played,
            f"Projected {mean:.1f} vs line {line:g} ({stat}) vs {opp}.",
            team=player.get("team"), ou=1 if side == "Over" else -1,
            pos=player.get("pos"), stat=stat, player=name))
    return out
