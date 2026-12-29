"""File pipeline lanes (W9, FP section 5): PDF and image, plus the `file_enrich` exchange.

Kept import-light on purpose: the mini worker imports `lanes.verdict` and `lanes.policy` (pure,
standard library only) without pulling in the service. The service side lives in `lanes.runner`.

  policy   who is trusted, caption "private", the untrusted-enrich switch, ID masking
  verdict  the file_enrich JSON schema and its validation (used by both sides)
  pdf      local PDF step: pdftotext -layout on the staging copy -> text or scanned
  image    local image step: sips/mdls on the staging copy, HEIC/large -> JPEG copy
  runner   the harbor-files side: staging copy, lane, request, verdict -> proposal, sidecars
  more     W19: routing + dispatch of the spreadsheet, office and video lanes; audio hand-off
  sheet    W19: CSV/XLSX structure and preview (stdlib)
  office   W19: textutil, pptx text, iWork/QuickLook preview
  video    W19: MP4/QuickTime header reader, one QuickLook keyframe, avconvert audio track
  zipxml   W19: bounded zip + expat streaming (no DTD)
"""
