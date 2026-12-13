"""Hermes gateway command for private Matrix workrooms."""

from .workroom import create_workroom


def register(ctx):
    async def command(raw_args, *, source=None):
        return await create_workroom(ctx, raw_args, source)

    ctx.register_command(
        "workroom", command,
        description="Create a private Matrix workroom with this Hermes agent",
        args_hint="<name>", busy_policy="dispatch",
    )
