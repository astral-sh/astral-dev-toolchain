"""Strip the Cargo target directory from Mach-O debug maps."""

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
    # Pass the adjusted arguments through the tool's compiler wrapper, if any.
    if wrapper := os.environ.pop("ASTRAL_RUSTC_WRAPPER", None):
        os.execvp(wrapper, [wrapper, rustc, *args])
    os.execvp(rustc, [rustc, *args])
