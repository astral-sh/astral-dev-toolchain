"""Link the original native archives so Mach-O debug maps can locate the objects."""

import os
import sys


def main() -> None:
    rustc, *args = sys.argv[1:]
    # -oso_prefix strips the target directory from debug-map paths. Passing
    # the directory through Cargo would also hash it into the object basenames,
    # so inject it after Cargo has chosen those names.
    if "linker=rust-lld" in args:
        prefix = os.environ["CARGO_TARGET_DIR"]
        args.extend(["-C", "link-arg=-oso_prefix", "-C", f"link-arg={prefix}/"])
    # With LTO, rustc can unpack bundled native objects into a temporary
    # archive whose path reaches the debug map and changes the Mach-O UUID.
    # Use the original archive so dsymutil can still find the objects.
    if "--target" in args:
        for i, arg in enumerate(args):
            if arg.startswith("-lstatic=") or (
                i and args[i - 1] == "-l" and arg.startswith("static=")
            ):
                args[i] = arg.replace("static=", "static:-bundle=", 1)
    # Pass the adjusted arguments through the tool's compiler wrapper, if any.
    if wrapper := os.environ.pop("ASTRAL_RUSTC_WRAPPER", None):
        os.execvp(wrapper, [wrapper, rustc, *args])
    os.execvp(rustc, [rustc, *args])
