"""QB rushing — the designed-run + scramble game, and which defenses handle it.

Mobile QBs are a real, uneven edge: a scrambler against a defense that can't contain
the pocket adds rushing yards, first downs, and broken-play explosives that a
pass-coverage read misses entirely. This isolates it from team rushing (which is RB
carries) so the matchup is honest:

  * **qb_rush_defense** — rushing yards (and EPA) a defense allows to QBs, from
    designed QB runs plus scrambles, per game, ranked (1 = stingiest, 32 = softest).
  * **qb_rushers** — each QB's rushing yards per game and scramble share, so we know
    who actually runs before pairing him with a soft/tough front.

Built from play-by-play we already load (rusher_player_id, qb_scramble, posmap). A QB
rush is a run where the ball-carrier is a QB or the play is a scramble.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def _qb_rushes(pbp: pd.DataFrame, posmap: dict, season: int | None) -> pd.DataFrame:
    if pbp is None or getattr(pbp, "empty", True):
        return pd.DataFrame()
    need = {"rusher_player_id", "posteam", "defteam", "yards_gained", "game_id"}
    if not need.issubset(pbp.columns):
        return pd.DataFrame()
    df = pbp
    if season is not None and "season" in df.columns:
        df = df[df["season"] == season]
    if "play_type" in df.columns:
        df = df[df["play_type"] == "run"]
    if df.empty:
        return pd.DataFrame()
    posmap = posmap or {}
    is_scramble = df["qb_scramble"] == 1 if "qb_scramble" in df.columns else False
    is_qb = df["rusher_player_id"].map(lambda p: posmap.get(str(p)) == "QB")
    qb = df[is_scramble | is_qb].copy()
    return qb


def qb_rush_defense(pbp: pd.DataFrame, posmap: dict, season: int | None = None) -> pd.DataFrame:
    """Per-defense QB rushing allowed: yards/game, EPA/rush, with ranks (1 = best D)."""
    qb = _qb_rushes(pbp, posmap, season)
    if qb.empty:
        return pd.DataFrame()
    g = qb.groupby("defteam").agg(
        qb_rush_yds=("yards_gained", "sum"),
        qb_rushes=("yards_gained", "size"),
        games=("game_id", "nunique"),
    )
    if "epa" in qb.columns:
        g["qb_rush_epa"] = qb.groupby("defteam")["epa"].mean()
    g["qb_rush_ypg"] = g["qb_rush_yds"] / g["games"].replace(0, np.nan)
    # rank: fewer yards/game allowed = stingier = rank 1
    g["qb_rush_ypg_rank"] = g["qb_rush_ypg"].rank(ascending=True, method="min")
    if "qb_rush_epa" in g.columns:
        g["qb_rush_epa_rank"] = g["qb_rush_epa"].rank(ascending=True, method="min")
    return g


def qb_rushers(pbp: pd.DataFrame, posmap: dict, season: int | None = None) -> pd.DataFrame:
    """Per-QB rushing: yards/game and scramble share. Indexed by rusher_player_id."""
    qb = _qb_rushes(pbp, posmap, season)
    if qb.empty:
        return pd.DataFrame()
    g = qb.groupby(["rusher_player_id", "posteam"]).agg(
        rush_yds=("yards_gained", "sum"),
        rushes=("yards_gained", "size"),
        games=("game_id", "nunique"),
    )
    if "qb_scramble" in qb.columns:
        g["scrambles"] = qb.groupby(["rusher_player_id", "posteam"])["qb_scramble"].sum()
        g["scramble_rate"] = g["scrambles"] / g["rushes"].replace(0, np.nan)
    g["rush_ypg"] = g["rush_yds"] / g["games"].replace(0, np.nan)
    g = g.reset_index().set_index("rusher_player_id")
    return g


def defense_rank(qb_def: pd.DataFrame, team: str):
    """(ypg_allowed, rank, n_defenses) for a defense vs QB rushing, or None."""
    if qb_def is None or getattr(qb_def, "empty", True) or team not in qb_def.index:
        return None
    r = qb_def.loc[team]
    if pd.isna(r.get("qb_rush_ypg_rank")):
        return None
    return (float(r["qb_rush_ypg"]), int(r["qb_rush_ypg_rank"]), int(len(qb_def)))
