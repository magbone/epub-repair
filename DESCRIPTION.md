# GitHub repository description (English)

Short (for the GitHub "About" field, under 350 characters):

Diagnose and repair unreadable EPUBs: rebuild missing ZIP central directories (including data-descriptor ZIPs), drop truncated entries, fix TOC jumps, and generate NCX tables of contents. Pure Python 3, no dependencies.

Longer version:

A dependency-free Python toolkit for EPUBs that refuse to open. Analyzes ZIP structure, CRCs, container metadata and chapter navigation (including TOC anchors and jump targets) to find the exact cause, then rebuilds the archive with a valid central directory, prunes dangling OPF/NCX references, fixes broken or duplicate TOC jumps, and creates an NCX from the spine when no TOC exists.
