"""Which UWorld is PIE client N's game world [17tm4671m6n, 17tm466zgg8, 17tm4670c22].

One root cause behind three tickets: a client's world was found by NAME ("UEDPIE_<N>_" package
prefix), and that prefix is shared by more than the client's play world. A level streamed into the
client (UEDPIE_1_L_AI under L_DevTest) is its own UWorld object with the same prefix but no game
instance, no game state, no pawns and time 0. Name-only matching could answer it, so every state
read on the client returned nothing.

The engine's own answer is the WorldContext: a world a client PLAYS in belongs to an
FWorldContext of type PIE whose PIEInstance is the client index, and that context owns the
UGameInstance. A streamed sublevel's package world has no context and no game instance. The C++
side (FAgentWorld::GetAllGameWorlds / ResolveClients) already resolves this way, so `rc
ExecuteConsoleCommand --client N` and every other plugin verb are right. Python cannot read
FWorldContext, so the exec preamble probes the same fact through the game instance
(`GameplayStatics.get_game_instance(world)` is non-null exactly for context-owned worlds).

This module is the pure decision. `exec_client` embeds `pick_client_worlds`'s source in the
editor-side preamble (the editor Python cannot import this package), so the function must stay
self-contained: standard library only, no module-level names.
"""

from __future__ import annotations


def pick_client_worlds(cands, live_name):
    """Choose one world per PIE client index.

    `cands` is a list of dicts, in ObjectIterator order:
      index  int   PIE instance parsed from the UEDPIE_<N>_ prefix
      name   str   the world's own name (the map name)
      ctx    bool|None  the world has a game instance (it is a WorldContext's world), None = unknown
      world  object the world itself, returned untouched
    `live_name` is the editor play world's map name, or None.

    Returns (found, dups, ignored):
      found    {index: world}
      dups     one index entry per extra candidate that lost to the pick (stale leaked worlds)
      ignored  {index: count} candidates dropped because they have no game instance (streamed
               sublevel worlds); reported so a refusal can say why a client "does not exist"

    Rules, in order. A candidate whose ctx is False is never a client's game world: dropped. If any
    candidate of an index has ctx True, ctx None ones are dropped too (known beats unknown). Of
    what is left, the one named like the live play world wins (leaked PIE worlds of an earlier
    session keep their prefix, 2c349d36), else the first.
    """
    by_index = {}
    ignored = {}
    for c in cands:
        if c.get("ctx") is False:
            ignored[c["index"]] = ignored.get(c["index"], 0) + 1
            continue
        by_index.setdefault(c["index"], []).append(c)
    found = {}
    dups = []
    for idx, lst in by_index.items():
        if any(c.get("ctx") is True for c in lst):
            lst = [c for c in lst if c.get("ctx") is True]
        pick = lst[0]
        for c in lst:
            if live_name is not None and c.get("name") == live_name:
                pick = c
                break
        found[idx] = pick["world"]
        dups.extend([idx] * (len(lst) - 1))
    return found, dups, ignored
