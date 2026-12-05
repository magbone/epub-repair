# GitHub repository description (English)

Short (for the GitHub "About" field, under 350 characters):

Diagnose and repair unreadable EPUBs: rebuild missing ZIP central directories, drop truncated entries, fix broken TOC links, and generate NCX tables of contents. Pure Python 3, no dependencies.

Longer version:

A dependency-free Python toolkit for EPUBs that refuse to open. Analyzes ZIP structure, CRCs, container metadata and chapter navigation to find the exact cause, then rebuilds the archive with a valid central directory, prunes dangling OPF/NCX references, and creates an NCX from the spine when no TOC exists.
