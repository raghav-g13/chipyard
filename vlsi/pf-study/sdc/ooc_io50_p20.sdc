# Naive out-of-context boundary for the tight-clock runs: every input arrives, and every output is required,
# at 50% of the 20 ns clock. The clock itself comes from Hammer.
set_input_delay 10.0 -clock [get_clocks clock] [all_inputs]
set_output_delay 10.0 -clock [get_clocks clock] [all_outputs]
