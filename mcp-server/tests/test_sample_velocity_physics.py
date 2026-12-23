"""`uap sample <actor> Velocity` must read the physics body for a simulating root (17tm466fyjg).

AActor::GetVelocity() is never filled while the root simulates physics, so the leaf returned
zeros. The leaf lives in the plugin C++ (no editor here), so this pins the source shape and the
help text.
"""
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SAMPLER = REPO / "Plugin" / "Source" / "UnrealAgentPlayerRuntime" / "Private" / "AgentSampler.cpp"
CLI = REPO / "mcp-server" / "src" / "unreal_agent_player" / "cli.py"


def _velocity_block() -> str:
    src = SAMPLER.read_text(encoding="utf-8")
    m = re.search(r'if \(Name == TEXT\("Velocity"\)\)(.*?)\n        return false;', src, re.DOTALL)
    assert m, "Velocity leaf not found in AgentSampler.cpp"
    return m.group(1)


def test_velocity_leaf_reads_physics_body_when_simulating():
    block = _velocity_block()
    assert "IsSimulatingPhysics()" in block
    assert "GetPhysicsLinearVelocity" in block
    # the old path stays as the fallback for pawns and non-physics actors
    assert "GetVelocity()" in block
    assert block.index("GetPhysicsLinearVelocity") < block.index("GetVelocity()")


def test_velocity_leaf_errors_instead_of_silent_zeros_without_a_body():
    block = _velocity_block()
    assert "IsValidBodyInstance" in block
    assert "no readable velocity" in block


def test_sample_help_mentions_physics_velocity():
    text = CLI.read_text(encoding="utf-8")
    assert "Velocity reads the physics body" in text
