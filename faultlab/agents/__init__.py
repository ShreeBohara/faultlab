"""Bring your own agent: one plain Python function, run on the built-in tasks.

    def agent(task):
        ...
        return report

``load_agent("my_agent.py:agent")`` or ``load_agent(agent)`` gives the adapter that ``TrialWorker`` runs.
"""

from faultlab.agents.function_agent import FunctionAgent
from faultlab.agents.loading import AgentLoadError, load_agent
from faultlab.agents.task import Task, Tool, TrialOver
from faultlab.lab.session import AgentError

__all__ = ["AgentError", "AgentLoadError", "FunctionAgent", "Task", "Tool", "TrialOver", "load_agent"]
