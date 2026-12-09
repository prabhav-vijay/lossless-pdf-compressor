# PDF Compressor

A local Python utility that compresses PDF files towards a user-defined
target file size. It provides both a graphical interface (GUI) and a
command-line interface (CLI).

The compressor attempts the least destructive methods first and only
converts pages into images when rasterization is explicitly enabled.

## Features

-   Compress a PDF to a target size specified in bytes, KB, or MB.
-   Use either a Tkinter graphical interface or the command line.
-   Apply lossless PDF optimization before recompressing images.
-   Downscale and re-encode embedded images when this reduces their
    size.
-   Optionally rasterize pages as a last resort for more aggressive
    compression.
-   Preserve the original input file by default.
-   Validate the generated PDF by reopening it, checking its page count,
    and rendering each page.
-   Write the output through a temporary file before replacing the
    destination.

## Requirements

### Software

-   **Python 3.8 or newer** is recommended.
-   **pip**, for installing the Python dependencies.
-   **Tkinter**, if you want to use the graphical interface. It is
    included with many standard Python installations, but on some Linux
    distributions it must be installed separately.
-   A PDF file to use as input.

### Python packages

Install the required packages:

``` bash
python -m pip install --upgrade pip
python -m pip install pymupdf pillow
```

To enable the optional font-subsetting dependency:

``` bash
python -m pip install fonttools
```

## CLI Usage

``` bash
python pdf_compressor.py INPUT.pdf --size TARGET
```

Specify an output path:

``` bash
python pdf_compressor.py input.pdf --size 500KB --output compressed.pdf
```

Allow rasterization if normal compression cannot meet the target:

``` bash
python pdf_compressor.py input.pdf --size 300KB --rasterize
```

Allow replacing an existing output file:

``` bash
python pdf_compressor.py input.pdf --size 500KB --output output.pdf --overwrite
```

Set a different maximum input size (in MB):

``` bash
python pdf_compressor.py input.pdf --size 2MB --max-input-mb 750
```

Accepted size units are `B`, `KB`, `MB`, and `GB` (case-insensitive).

## Privacy

The supplied script processes the PDF locally using the installed Python
libraries. It contains no code for uploading the document to a remote
service. The input file is read from the local filesystem and the output
is written to the destination path you choose.
