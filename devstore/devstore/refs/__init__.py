"""Reference agents used to calibrate a task family.

* baseline  原始 API 的全部接口 + 最简 system prompt
* prompt    只改 system prompt：把从公开集里能总结出的规则和做法都写进去
* harness   工具设计 + 治理 hook（Lab2 的参考答案思路），system prompt 与 baseline 相同

如果 prompt 的得分接近 harness，说明这道题考的是提示词而不是 harness，需要改题。
"""
