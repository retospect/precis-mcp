"""Adapt the four dispatch tools to Precis handlers and request gates.

The host expands bare handles, mixed searches and nested plugin paths before
both authorization and execution. Both use the same registry. A mounted Python
reader gets an optional note store only while a Content note door is active.

The Oracle kind is the plugin of the ``precis-oracle`` wheel, found in the
``precis.mcpd_kinds`` entry-point group. It reads its traditions out of its
own wheel and needs no handler, table or job of this package. The host
mounts no ``package-file/get``; the request gates still judge that path as a
read of all of Oracle, so one entry's grant never opens a whole file.
"""
