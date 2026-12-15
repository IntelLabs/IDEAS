#
# Copyright (C) 2026 Intel Corporation
#
# SPDX-License-Identifier: Apache-2.0
#

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from textwrap import dedent

from .ast import CSource, Symbol, SymbolName
from .ast_rust import BindgenName, CodeRust, strip_cfg_test, strip_exports, strip_visibility
from .tools import Crate
from .bindgen import C_INTEROP_TRAIT, HYBRID_LINTS, wrap_values
from .bindgen import bindgen_types, bindgen_bindings, split_items

logger = logging.getLogger("ideas.hybrid")

# Tests still run under libtest so they need `std`
NO_STD_HEADER = CodeRust("#![no_std]\n\n#[cfg(test)]\nextern crate std;")
# Safe crate alias for other crates
SAFE_CRATE = "safe_crate"


@dataclass(frozen=True)
class HybridState:
    types: Mapping[BindgenName, CodeRust] = field(default_factory=dict)
    consts: Mapping[BindgenName, CodeRust] = field(default_factory=dict)
    externs: tuple[CodeRust, ...] = ()
    wrappers: Mapping[SymbolName, CodeRust] = field(default_factory=dict)
    scaffolding: frozenset[SymbolName] = frozenset()
    main_from: str | None = None
    c_stranded: bool = False

    @property
    def types_code(self) -> CodeRust:
        return CodeRust.join(self.types.values())

    def render(self, *, export_scaffolding: bool = True) -> CodeRust:
        if export_scaffolding:
            wrappers = list(self.wrappers.values())
        else:
            # Tests already passed against the hybrid; scaffolding may still be installed as a
            # callback by other wrappers, so it stays but is not exported
            wrappers = [
                strip_cfg_test(
                    strip_visibility(strip_exports(w)) if n in self.scaffolding else w
                )
                for n, w in self.wrappers.items()
            ]
        return CodeRust.join(
            [
                C_INTEROP_TRAIT,
                self.types_code,
                wrap_values(CodeRust.join(self.consts.values()), *self.externs),
                *wrappers,
            ]
        )


@dataclass(frozen=True)
class HybridSnapshot:
    state: HybridState
    c_src: bytes


class Hybrid:
    def __init__(
        self,
        crate: Crate,
        sys_crate: Crate,
        ffi_crate: Crate | None = None,
    ):
        if crate.lib_src_path is None and crate.main_src_path is None:
            raise ValueError(f"Crate {crate.name} has neither lib.rs nor main.rs!")
        if crate.no_std and crate.main_src_path is not None:
            raise ValueError("`no_std` is only supported for libraries!")
        assert sys_crate.lib_name is not None
        assert sys_crate.lib_src_path is not None
        self.no_std = crate.no_std
        self._crate = crate
        self._ffi_crate = ffi_crate
        self._c_src = CSource(sys_crate.lib_src_path.with_suffix(".c"), sys_crate.target)
        self._sys_lib_name = sys_crate.lib_name
        self._state = HybridState()
        self._bindings: dict[SymbolName, CodeRust] = {}
        self._flush()

    @property
    def crate(self) -> Crate:
        return self._crate

    @property
    def types(self) -> Mapping[BindgenName, CodeRust]:
        return self._state.types

    @property
    def consts(self) -> Mapping[BindgenName, CodeRust]:
        return self._state.consts

    @property
    def externs(self) -> tuple[CodeRust, ...]:
        return self._state.externs

    @property
    def wrappers(self) -> Mapping[SymbolName, CodeRust]:
        return self._state.wrappers

    @property
    def types_code(self) -> CodeRust:
        return self._state.types_code

    @property
    def bindings(self) -> Mapping[SymbolName, CodeRust]:
        return self._bindings

    @property
    def c_src(self) -> CSource:
        return self._c_src

    def render(self) -> CodeRust:
        return self._state.render()

    def set_types(
        self, types: Mapping[BindgenName, CodeRust], consts: Mapping[BindgenName, CodeRust]
    ):
        self._state = replace(self._state, types=types, consts=consts)
        self._flush()

    def add_externs(self, externs: Iterable[CodeRust]):
        self._state = replace(self._state, externs=(*self._state.externs, *externs))
        self._flush()

    def import_symbols(self, symbols: Iterable[Symbol]):
        symbols = list(symbols)
        # Variables' bindings name the imported types
        self._import_types(symbols)
        self._import_variables(symbols)

    def _import_types(self, symbols: list[Symbol]):
        # An anonymous record has no name to allowlist, so bindgen only reaches it through
        # whatever names the field that uses it
        items = bindgen_types(
            self._c_src,
            [n for s in symbols if (n := s.bindgen_name) is not None],
            use_core=self.no_std,
        )
        types, consts = split_items(items)
        self.set_types(types, consts)

        # bindgen renames nested records after their whole ancestor chain, so a wrong
        # `bindgen_name` silently yields a type slice that never declares the item the
        # wrapper will `impl CInterop for`
        missing = sorted(
            {
                bindgen_name
                for s in symbols
                if s.is_struct and s.is_externally_visible
                if (bindgen_name := s.bindgen_name) is not None and bindgen_name not in types
            }
        )
        if missing:
            logger.warning(
                f"bindgen did not declare wrappable type(s): {', '.join(missing)}. "
                "Wrapping them will fail to build."
            )

    def _import_variables(self, symbols: list[Symbol]):
        variables = [s for s in symbols if s.is_variable]
        if not variables:
            return

        self._c_src.make_global_([s.spelling for s in variables])
        bindings = bindgen_bindings(
            self._c_src,
            [s.spelling for s in variables],
            self._state.types_code,
            self.no_std,
        )
        for symbol in variables:
            self._bindings[symbol.name] = bindings[symbol.spelling]
        self.add_externs([bindings[s.spelling] for s in variables])

        self._crate.vcs.add(self._c_src.path)

    def wrap(
        self,
        name: SymbolName,
        wrapper: CodeRust,
        *,
        c_symbol: str | None = None,
        scaffolding: bool = False,
    ):
        # Hands `name` to Rust; a wrapper exporting `c_symbol` needs C's definition gone or the
        # two collide at link time
        if c_symbol is not None:
            self._c_src.make_extern_(c_symbol)
            self._crate.vcs.add(self._c_src.path)
        names = self._state.scaffolding - {name}
        if scaffolding:
            names |= {name}
        self._state = replace(
            self._state,
            wrappers={**self._state.wrappers, name: wrapper},
            scaffolding=names,
        )
        self._flush()

    def take_over_main(self):
        # Declare the C entrypoint chain as extern so Rust owns the definition and we avoid
        # duplicate entrypoint symbols at link time.
        self._c_src.make_extern_("main")
        self._c_src.make_extern_("__ideas_entry")
        self._c_src.make_extern_("__ideas_c_main")
        self._crate.vcs.add(self._c_src.path)

        self._state = replace(self._state, main_from=SAFE_CRATE)
        self._flush()

    def strand_c(self):
        # Drop every C body no wrapper replaced so nothing can link the originals. Whatever the
        # translation did reach survives, but it can no longer be propped up by the C it skipped.
        self._c_src.make_extern_(self._c_src.function_definitions())
        self._crate.vcs.add(self._c_src.path)

        self._state = replace(self._state, c_stranded=True)
        self._flush()

    def snapshot(self) -> HybridSnapshot:
        return HybridSnapshot(state=self._state, c_src=self._c_src.path.read_bytes())

    def restore(self, snapshot: HybridSnapshot):
        self._state = snapshot.state
        self._flush()
        self._c_src.path.write_bytes(snapshot.c_src)
        self._crate.vcs.add(self._c_src.path)

    def adopt_c_entrypoint(self):
        result_type, arity = self._c_src.function_signature("main")
        if result_type not in {"int", "void"}:
            raise NotImplementedError(f"Unhandled `main` return type `{result_type}`!")
        if arity not in {0, 2, 3}:
            raise NotImplementedError(f"Unhandled `main` parameter count {arity}!")

        self._c_src.preserve_main_fallthrough_return_()
        self._c_src.rename_({"main": "__ideas_c_main"})

        # Emitting the call in C lets the C compiler check it against the real prototype, so a
        # misread `main` signature is a build error instead of silent UB
        match arity:
            case 0:
                call = "__ideas_c_main()"
                environ = ""
            case 2:
                call = "__ideas_c_main(argc, argv)"
                environ = ""
            case 3:
                call = "__ideas_c_main(argc, argv, environ)"
                environ = "extern char **environ;"
            case nparams:
                raise NotImplementedError(f"Unhandled `main` parameter count {nparams}!")

        if result_type == "int":
            call_statement = f"return {call};"
        else:
            call_statement = f"{call};\n        return 0;"

        entry = dedent(
            f"""
            {environ}
            int __ideas_entry(int argc, char **argv) {{
                {call_statement}
            }}
            """
        )

        with self._c_src.path.open("a") as c_src:
            c_src.write(entry)

            # Keep the -sys crate's bin linkable on its own; in the hybrid the linker prefers
            # Rust's strong `main` and this trampoline goes unused
            c_src.write(
                dedent(
                    """
                    __attribute__((weak)) int main(int argc, char **argv) {
                        return __ideas_entry(argc, argv);
                    }
                    """
                )
            )
        self._crate.vcs.add(self._c_src.path)

    def _flush(self):
        crate_allow = HYBRID_LINTS

        # Link the -sys crate to resolve the C symbols no wrapper replaced; rustc drops it
        # unless something names it, and wrapping is never exhaustive
        link_sys = CodeRust(f"use {self._sys_lib_name} as _;")
        header = NO_STD_HEADER if self.no_std else CodeRust()
        body = header + link_sys + self._state.render()

        if (lib_src_path := self._crate.lib_src_path) is not None:
            lib_src_path.parent.mkdir(parents=True, exist_ok=True)
            lib_src_path.write_text(str(crate_allow + body))
            self._crate.vcs.add(lib_src_path)

        if (main_src_path := self._crate.main_src_path) is not None:
            if (main_from := self._state.main_from) is not None:
                # C's `main` is now extern-only, so the -rs crate supplies the entrypoint
                root = CodeRust(f"use {main_from}::main;")
            elif self._state.c_stranded:
                # `__ideas_entry` went with the rest of the C, so the binary has to be able to
                # link without it; failing loudly beats exiting 0 without running anything
                root = CodeRust(
                    dedent("""\
                    fn main() {
                        unimplemented!("`main` was never translated to Rust");
                    }
                    """)
                )
            else:
                # C still owns the program logic, but Rust owns the entrypoint and calls in.
                root = CodeRust(
                    dedent("""\
                    unsafe extern "C" {
                        fn __ideas_entry(argc: std::ffi::c_int, argv: *mut *mut std::ffi::c_char) -> std::ffi::c_int;
                    }

                    fn main() -> std::process::ExitCode {
                        use std::ffi::{c_char, c_int, CString};

                        let mut args: Vec<Vec<u8>> = std::env::args_os()
                            .map(|arg| {
                                CString::new(arg.into_encoded_bytes())
                                    .expect("NUL in argument")
                                    .into_bytes_with_nul()
                            })
                            .collect();
                        let argc = args.len() as c_int;
                        let mut argv: Vec<*mut c_char> = args.iter_mut().map(|a| a.as_mut_ptr().cast()).collect();
                        argv.push(std::ptr::null_mut());
                        // SAFETY: `args` owns the NUL-terminated strings and remains alive for the call.
                        //         `argv` points to those strings and ends with a null pointer.
                        let code = unsafe { __ideas_entry(argc, argv.as_mut_ptr()) };
                        std::process::ExitCode::from(code as u8)
                    }
                    """)
                )

            if lib_src_path is not None:
                # Compile lib.rs into the bin as a private module instead of depending on the lib
                # crate. The crate-root warning policy applies to this module too.
                root += CodeRust(f'#[path = "{lib_src_path.name}"]\nmod hybrid;')
            else:
                root += body

            root = crate_allow + root
            main_src_path.parent.mkdir(parents=True, exist_ok=True)
            main_src_path.write_text(str(root))
            self._crate.vcs.add(main_src_path)

        if self._ffi_crate is not None and (ffi_src_path := self._ffi_crate.lib_src_path):
            # After `strand_c`, -sys holds no C functions, only the globals' storage the sync
            # helpers read and write, so linking it keeps every wrapper as it was in the hybrid
            ffi_body = (
                crate_allow + header + link_sys + self._state.render(export_scaffolding=False)
            )
            ffi_src_path.write_text(str(ffi_body))
            self._ffi_crate.vcs.add(ffi_src_path)
