// Command compact_coverage_profile merges duplicate mode:set coverage records.
// Go's all-package -coverpkg profile contains one copy of each instrumented
// block per tested package. Keep only each block's logical OR before upload.
package main

import (
	"bufio"
	"bytes"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sort"
	"time"
)

const maxCoverageLine = 1 << 20

var excludedPaths = [][]byte{
	[]byte("pkg/pb"),
	[]byte("pkg/sql/parsers/goyacc"),
	[]byte("yaccpar"),
}

func excludedCoveragePath(path []byte) bool {
	for _, fragment := range excludedPaths {
		if bytes.Contains(path, fragment) {
			return true
		}
	}
	return false
}

// coveragePackages applies the report's exclusions before instrumentation.
// This only selects counters; the workflow still executes every test package.
func coveragePackages(in io.Reader, out io.Writer) error {
	reader := bufio.NewScanner(in)
	var packages bytes.Buffer
	for reader.Scan() {
		name := reader.Bytes()
		if len(name) == 0 || bytes.ContainsAny(name, " ,\t\r\\") {
			return errors.New("invalid coverage package name")
		}
		if excludedCoveragePath(name) {
			continue
		}
		if packages.Len() > 0 {
			packages.WriteByte(',')
		}
		packages.Write(name)
	}
	if err := reader.Err(); err != nil {
		return err
	}
	if packages.Len() == 0 {
		return errors.New("empty coverage instrumentation scope")
	}
	packages.WriteByte('\n')
	_, err := packages.WriteTo(out)
	return err
}

// collectHits retains one key per distinct (source range, statement count), not
// one key per input row. The common duplicate lookup does not retain a copy of
// the reader's buffer.
func collectHits(in io.Reader, hits map[string]bool) error {
	reader := bufio.NewReaderSize(in, maxCoverageLine)
	header, err := reader.ReadSlice('\n')
	if err != nil || !bytes.Equal(header, []byte("mode: set\n")) {
		return fmt.Errorf("invalid mode:set coverage header: %w", errOrInvalid(err))
	}

	lineNumber := 1
	for {
		line, readErr := reader.ReadSlice('\n')
		if errors.Is(readErr, io.EOF) && len(line) == 0 {
			break
		}
		if readErr != nil {
			return fmt.Errorf("coverage line %d is incomplete or exceeds %d bytes: %w", lineNumber+1, maxCoverageLine, readErr)
		}
		lineNumber++
		line = line[:len(line)-1]
		firstSpace := bytes.IndexByte(line, ' ')
		if firstSpace <= 0 {
			return fmt.Errorf("malformed coverage line %d", lineNumber)
		}
		secondRel := bytes.IndexByte(line[firstSpace+1:], ' ')
		if secondRel <= 0 {
			return fmt.Errorf("malformed coverage line %d", lineNumber)
		}
		secondSpace := firstSpace + 1 + secondRel
		if !decimal(line[firstSpace+1 : secondSpace]) {
			return fmt.Errorf("invalid statement count on coverage line %d", lineNumber)
		}
		count, valid := positiveDecimal(line[secondSpace+1:])
		if !valid {
			return fmt.Errorf("invalid hit count on coverage line %d", lineNumber)
		}

		if excludedCoveragePath(line[:firstSpace]) {
			continue
		}
		keyBytes := line[:secondSpace]
		if previous, exists := hits[string(keyBytes)]; exists {
			if count && !previous {
				hits[string(keyBytes)] = true
			}
			continue
		}
		hits[string(keyBytes)] = count
	}
	// A successful go test can leave just the header (e.g. TestMain
	// exits before m.Run). Other passes must not mask the missing rows.
	if lineNumber == 1 {
		return errors.New("coverage profile has no records")
	}
	return nil
}

func compact(out io.Writer, inputs ...io.Reader) (int, error) {
	hits := make(map[string]bool, 65536)
	for i, input := range inputs {
		if err := collectHits(input, hits); err != nil {
			return 0, fmt.Errorf("coverage input %d: %w", i+1, err)
		}
	}
	if len(hits) == 0 {
		return 0, errors.New("empty compacted coverage profile")
	}

	keys := make([]string, 0, len(hits))
	for key := range hits {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	writer := bufio.NewWriterSize(out, 1<<20)
	if _, err := writer.WriteString("mode: set\n"); err != nil {
		return 0, err
	}
	for _, key := range keys {
		if _, err := writer.WriteString(key); err != nil {
			return 0, err
		}
		if hits[key] {
			if _, err := writer.WriteString(" 1\n"); err != nil {
				return 0, err
			}
		} else {
			if _, err := writer.WriteString(" 0\n"); err != nil {
				return 0, err
			}
		}
	}
	if err := writer.Flush(); err != nil {
		return 0, err
	}
	return len(hits), nil
}

func decimal(value []byte) bool {
	if len(value) == 0 {
		return false
	}
	for _, digit := range value {
		if digit < '0' || digit > '9' {
			return false
		}
	}
	return true
}

func positiveDecimal(value []byte) (bool, bool) {
	if !decimal(value) {
		return false, false
	}
	for _, digit := range value {
		if digit != '0' {
			return true, true
		}
	}
	return false, true
}

func errOrInvalid(err error) error {
	if err != nil {
		return err
	}
	return errors.New("unexpected header")
}

// Close every input before publishing, including in-place compaction.
func compactSources(out io.Writer, sources []string) (size int64, blocks int, err error) {
	var inputs []io.Reader
	for _, source := range sources {
		input, openErr := os.Open(source)
		if openErr != nil {
			return 0, 0, openErr
		}
		defer func() { err = errors.Join(err, input.Close()) }()
		info, statErr := input.Stat()
		if statErr != nil {
			return 0, 0, statErr
		}
		if !info.Mode().IsRegular() {
			return 0, 0, fmt.Errorf("coverage input is not a regular file: %s", source)
		}
		size += info.Size()
		inputs = append(inputs, input)
	}
	blocks, err = compact(out, inputs...)
	return size, blocks, err
}

func compactFile(path string, sources ...string) error {
	started := time.Now()
	if len(sources) == 0 {
		sources = []string{path}
	}
	temporary, err := os.CreateTemp(filepath.Dir(path), filepath.Base(path)+".compacted.*")
	if err != nil {
		return err
	}
	temporaryPath := temporary.Name()
	defer os.Remove(temporaryPath)
	defer func() {
		if temporary != nil {
			_ = temporary.Close()
		}
	}()
	size, blocks, err := compactSources(temporary, sources)
	if err != nil {
		return err
	}
	if err := temporary.Close(); err != nil {
		return err
	}
	temporary = nil
	outputInfo, err := os.Stat(temporaryPath)
	if err != nil {
		return err
	}
	if err := os.Rename(temporaryPath, path); err != nil {
		return err
	}
	fmt.Printf("UT coverage profile compacted from %d to %d bytes; blocks=%d elapsed_seconds=%.1f\n",
		size, outputInfo.Size(), blocks, time.Since(started).Seconds())
	return nil
}

func main() {
	var err error
	switch {
	case len(os.Args) == 2 && os.Args[1] == "-packages":
		err = coveragePackages(os.Stdin, os.Stdout)
	case len(os.Args) == 2 && os.Args[1] != "-merge":
		err = compactFile(os.Args[1])
	case len(os.Args) >= 4 && os.Args[1] == "-merge":
		err = compactFile(os.Args[2], os.Args[3:]...)
	default:
		fmt.Fprintln(os.Stderr, "usage: compact_coverage_profile PROFILE | -merge OUTPUT INPUT... | -packages < PACKAGE_LIST")
		os.Exit(2)
	}
	if err != nil {
		fmt.Fprintf(os.Stderr, "coverage profile processing failed: %v\n", err)
		os.Exit(1)
	}
}
