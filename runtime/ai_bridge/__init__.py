"""
AI Bridge — two-way link between the MCP server and Cubase's MIDI Remote API.

Cubase side: runtime/midi_remote/kistudio_aibridge.js (generated from
runtime/ai_bridge/script_template.js by outputs/generate_ai_bridge.py).
Python side: protocol (SysEx framing), client (ports + state cache),
ops (mixer / inserts / transport / commands), tools (MCP tool layer).
"""
