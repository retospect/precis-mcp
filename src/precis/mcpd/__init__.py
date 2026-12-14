"""Adapt the four dispatch tools to Precis handlers and request gates.

The Oracle plugin contributes a directory of original YAML. Where dispatch
supports package files, ``package-file/get`` uses the library reader and the
Oracle read gate. The host enables this reader only for a single owner.
The regular Oracle actions use the existing indexed entries.
"""
