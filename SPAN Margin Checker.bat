@echo off
rem SPAN Margin Checker: desktop app to check SPAN + exposure margin for a positions file
cd /d "%~dp0"
start "" pythonw margin_gui.py
