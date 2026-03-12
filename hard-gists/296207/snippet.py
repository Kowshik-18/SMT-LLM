#!/usr/bin/env python

import urllib.request, urllib.error, urllib.parse
import Image
import io

imgdata = urllib.request.urlopen("http://www.google.co.jp/intl/ja_jp/images/logo.gif").read()
img = Image.open(io.StringIO(imgdata))
img.save("goog.png")
