#!/usr/bin/env python3
import sys
from PIL import Image
import pytesseract


def main():
    if len(sys.argv) < 2:
        print("")
        return
    image_path = sys.argv[1]
    try:
        img = Image.open(image_path)
        text = pytesseract.image_to_string(img)
        print(text.strip())
    except Exception:
        print("")


if __name__ == "__main__":
    main()
