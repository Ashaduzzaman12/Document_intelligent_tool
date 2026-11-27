01_clean_digital_invoice.pdf         digital PDF -> everything extracted, no issues
02_wrong_total.pdf                   printed total is wrong -> TOTAL_MISMATCH, needs review
03_missing_customer_and_date.pdf     fields absent -> returned as null (not invented) + MISSING_FIELD
04_three_invoices_in_one_pdf.pdf     one PDF, three invoices -> segmented
05_multi_page_invoice.pdf            one invoice over several pages, 43 line items -> merged
06_scanned_clean.png                 OCR (clean quality)
07_scanned_skewed_noisy.jpg          OCR (mild quality)
08_scanned_poor_quality.png          OCR (poor quality) -> low confidence, flagged for review
09_scanned_as_pdf.pdf                image-only PDF -> per-page OCR fallback
10_ledger_two_sheets.xlsx            Excel: summary sheet + line-items sheet joined by invoice number
11_flat_export.csv                   semicolon CSV, one row per line item -> grouped into invoices
12_duplicate_original.pdf            first copy of an invoice
13_duplicate_resend.pdf              same invoice re-sent in another layout -> DUPLICATE_INVOICE
14_cross_check_invoice.pdf           PDF invoice ...
15_cross_check_erp_export.xlsx       ... vs ERP export with a different total -> CROSS_MISMATCH on both
16_corrupted.pdf                     truncated file -> fails cleanly with a reason, reprocessable
17_wrong_extension.png               binary junk named .png -> rejected as corrupt
