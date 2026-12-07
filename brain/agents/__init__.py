"""Agents: tasks the companion hands to a model that works through them step by
step (docs/ADR_SKILLS_AND_AGENT_ORCHESTRATION.md, 4.5 and 5).

`store` keeps the record, `plan` clears what an agent says it will do, `loop`
is the agent itself, `manager` starts, watches and cancels them.
"""
