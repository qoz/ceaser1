@echo off
title Crypto Puzzles
py -3 "%~dp0puzzle_server.py"
if errorlevel 1 pause
