"""Hermes gateway command for private Matrix workrooms."""

from .workroom import HELP, execute_command, parse_args


def register(ctx):
    async def command(raw_args, *, source=None):
        parsed = parse_args(raw_args)
        if parsed is None:
            return HELP
        return await execute_command(ctx, parsed, source)

    ctx.register_command(
        "workroom", command,
        description="Create, list or manage private Matrix workrooms. Use /workroom help.",
        args_hint="<action>", busy_policy="dispatch",
    )
