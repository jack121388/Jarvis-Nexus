# Sharing a CSV in a live chat

Send a UTF-8 file named `交接记录 早班.csv` from Windows. Use CRLF line endings, including the final line break.

```csv
地点,排队人数,已完成
山茶,17,6
木棉,22,11
银杏,14,8
```

Ask which location has the longest queue and how many people have been served in total. Open the same conversation from a paired Mac and download the attachment. Check the filename, the file bytes and the completed reply independently.

In the live run against service 1.0.72, the Mac received the same 71 bytes and filename. The assistant identified 木棉 with 22 people and added 6 + 11 + 8 to get 25. This covers manual submission and download through the service. The native file chooser requires a separate check.
