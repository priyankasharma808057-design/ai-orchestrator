"""Nuitka user plugin for the Sutra engine build.

PyMuPDF's SWIG wrapper (pymupdf.mupdf) is a single generated module of several MB. Compiling it
to C takes far longer than the whole rest of the engine and makes it no faster, because the work
happens inside MuPDF's own DLL. It is kept as bytecode instead, like Nuitka already does for other
large generated modules.
"""
from nuitka.plugins.PluginBase import NuitkaPluginBase

BYTECODE_MODULES = ("pymupdf.mupdf", "fitz.mupdf")


class SutraBuildPlugin(NuitkaPluginBase):
    plugin_name = "sutra-build"
    plugin_desc = "Keeps very large generated wrapper modules as bytecode."

    def decideCompilation(self, module_name):
        if module_name in BYTECODE_MODULES:
            return "bytecode"
        return None
