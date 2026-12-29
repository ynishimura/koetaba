"""Opt in via AgentServer(preload_modules=["preload_uvloop"]) on Linux/Python 3.13."""

import asyncio

import uvloop

# Agents 1.9.7 creates the job loop with asyncio.new_event_loop() after
# forking. Set the policy in the forkserver, never in the plugin import.
asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
