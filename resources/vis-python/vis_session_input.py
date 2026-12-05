"""Send blocking input forms through the session's admitted service."""


def ask(sdk, args, binding):
    from blockether.vis import errors
    from blockether.vis._backend._extension_services import _has_input_validator
    from blockether.vis._backend._routes import RouteDispatch

    if _has_input_validator(args["nodes"]):
        raise errors.NotSupported(
            "A package input dialog cannot run a validator. "
            "Use a live view with a submit button and a declared app action."
        )
    request = RouteDispatch().require("hitl.ask", args, binding).body
    return sdk._invoke("ask_form", request)
