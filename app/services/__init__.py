"""Business services: users, friends, chat.

Each service owns its own state and is constructed once at startup, then
injected. Swapping the in-memory stores for SQLAlchemy repositories is a
constructor change, not a rewrite of call sites.
"""
