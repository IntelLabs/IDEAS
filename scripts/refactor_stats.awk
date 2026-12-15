function clean_field(value) {
  gsub(/[[:cntrl:]]/, " ", value)
  return value
}

function comma_group(value, text, result) {
  text = sprintf("%.0f", value)
  while (length(text) > 3) {
    result = "," substr(text, length(text) - 2) result
    text = substr(text, 1, length(text) - 3)
  }
  return text result
}

BEGIN {
  if (mode == "report") {
    FS = "\t"
    verbose = (verbose == "1")
  }
}

mode == "record" {
  if ($0 ~ / - Attempt [0-9]+ /) gates = ""
  if ($0 ~ / - Gate [^:]+: FAIL/) {
    gate = $0
    sub(/.* - Gate /, "", gate)
    sub(/: FAIL.*/, "", gate)
    gates = gates (gates ? "," : "") gate
  }
  if ($0 ~ /\]\[ERROR\] - / && error == "") {
    error = $0
    sub(/.*\]\[ERROR\] - /, "", error)
  }
  if ($0 ~ /Refactor of `[^`]+` (succeeded|failed) \[/) {
    outcome = ($0 ~ /Refactor of `[^`]+` succeeded/) ? "SUCCEEDED" : "FAILED"
    usage = $0
    sub(/^.*Refactor of `[^`]+` (succeeded|failed) \[/, "", usage)
    sub(/\].*$/, "", usage)

    if (usage ~ /^\$[0-9.]+, /) {
      cost = usage
      sub(/,.*/, "", cost)
      sub(/^\$/, "", cost)
      sub(/^\$[0-9.]+, /, "", usage)
    }

    if (usage ~ /^[0-9,]+ tok \([0-9,]+ in \/ [0-9,]+ out\)/) {
      token_count = usage
      sub(/ tok.*/, "", token_count)
      input_tokens = usage
      sub(/^[^(]*\(/, "", input_tokens)
      sub(/ in \/.*$/, "", input_tokens)
      output_tokens = usage
      sub(/^.*\/ /, "", output_tokens)
      sub(/ out.*/, "", output_tokens)
      gsub(/,/, "", token_count)
      gsub(/,/, "", input_tokens)
      gsub(/,/, "", output_tokens)
    }

    if (match(usage, /\([0-9,]+ calls unpriced\)/)) {
      unpriced_calls = substr(usage, RSTART, RLENGTH)
      gsub(/[^0-9]/, "", unpriced_calls)
    }
  }
}

mode == "report" {
  if (records++ == 0) {
    printf "Example / crate\tOutcome\tCost\tTotal tokens\tInput tokens\tOutput tokens\tUnpriced calls"
    if (verbose) printf "\tFailed gates\tError"
    printf "\n"
  }

  if ($2 == "SUCCEEDED") succeeded++
  total_cost += $3
  if (length($3)) priced++
  total_tokens += $4
  input_total += $5
  output_total += $6
  unpriced_total += $7

  if (verbose) {
    printf "%s\t%s\t%s\t%s\t%s\t%s\t%s", \
      $1, $2, (length($3) ? sprintf("$%.4f", $3) : "N/A"), \
      (length($4) ? comma_group($4) : "N/A"), \
      (length($5) ? comma_group($5) : "N/A"), \
      (length($6) ? comma_group($6) : "N/A"), \
      (length($7) ? comma_group($7) : "0")
    printf "\t%s\t%s\n", ($8 ? "gates=" $8 : ""), $9
  }
}

END {
  if (mode == "record") {
    example = FILENAME
    sub(/\/refactor\.log$/, "", example)
    marker = "/" translation "/"
    position = index(example, marker)
    if (position) {
      example = substr(example, 1, position - 1) "/" substr(example, position + length(marker))
    }
    if (NR == 0) {
      outcome = "FAILED"
      error = "(empty log)"
    }
    printf "%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n", \
      clean_field(example), outcome ? outcome : "FAILED", cost, token_count, \
      input_tokens, output_tokens, unpriced_calls, clean_field(gates), clean_field(error)
    exit
  }

  if (mode != "report") exit

  if (records == 0) {
    print "No refactor logs found."
    exit
  }

  printf "%s\t%s\t%s\t%s\t%s\t%s\t%s", \
    (priced ? sprintf("TOTAL (%d priced)", priced) : "TOTAL"), \
    sprintf("%.1f%% succeeded", 100 * succeeded / records), \
    (priced ? sprintf("$%.4f", total_cost) : "N/A"), \
    comma_group(total_tokens), comma_group(input_total), comma_group(output_total), \
    comma_group(unpriced_total)
  if (verbose) printf "\t\t"
  printf "\n"
}
