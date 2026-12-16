# Naive out-of-context boundary: every input arrives, and every output is required, at 50% of the 40 ns clock.
# Used by the ooc-naive runs, which need no full-chip run first. The clock itself comes from Hammer.
set_input_delay 20.0 -clock [get_clocks clock] [all_inputs]
set_output_delay 20.0 -clock [get_clocks clock] [all_outputs]
