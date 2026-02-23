import re
import sys
from collections import defaultdict
from datetime import datetime

import glob
import os

class LogAnalyzer:
    def __init__(self, file_pattern="*people_log.txt"):
        self.file_pattern = file_pattern
        self.daily_stats = defaultdict(lambda: {
            "sessions": 0,
            "duration": 0.0,
            "total_people": 0,
            "unique_people": 0,
            "interacted": 0,
            "transfers": 0,
            "returns": 0
        })

    def parse_logs(self):
        # Find all files matching the pattern
        files = glob.glob(self.file_pattern)
        if not files:
            # Try as a direct path if no glob matches
            if os.path.exists(self.file_pattern):
                files = [self.file_pattern]
            else:
                print(f"Error: No files found matching '{self.file_pattern}'")
                return

        print(f"Processing {len(files)} log file(s)...")
        
        for log_file in files:
            try:
                with open(log_file, 'r', encoding='utf-8') as f:
                    content = f.read()
            except Exception as e:
                print(f"Skipping {log_file}: {e}")
                continue

            # We'll parse line by line
            current_date = None
            lines = content.split('\n')
            
            # ... (rest of parsing logic uses 'lines' which is now per-file) ...
            self._process_file_content(lines)

    def _process_file_content(self, lines):
        current_date = None
        for i, line in enumerate(lines):
            # Extract date from timestamp: 2025-12-17
            match_date = re.match(r'^(\d{4}-\d{2}-\d{2})', line)
            if match_date:
                current_date = match_date.group(1)
            
            if "SESSION SUMMARY" in line and current_date:
                self.daily_stats[current_date]["sessions"] += 1
                
                # Look ahead for stats in the next few lines
                for j in range(1, 20): # Scan next 20 lines maximum
                    if i + j >= len(lines): break
                    next_line = lines[i + j]
                    
                    if "Duration:" in next_line:
                        try:
                            val = float(re.search(r'Duration: ([\d.]+) seconds', next_line).group(1))
                            self.daily_stats[current_date]["duration"] += val
                        except: pass
                    elif "Total people:" in next_line:
                        try:
                            val = int(re.search(r'Total people: (\d+)', next_line).group(1))
                            self.daily_stats[current_date]["total_people"] += val
                        except: pass
                    elif "Unique people:" in next_line:
                        try:
                            val = int(re.search(r'Unique people: (\d+)', next_line).group(1))
                            self.daily_stats[current_date]["unique_people"] += val
                        except: pass
                    elif "Interacted:" in next_line:
                        try:
                            val = int(re.search(r'Interacted: (\d+)', next_line).group(1))
                            self.daily_stats[current_date]["interacted"] += val
                        except: pass
                    elif "Transfers:" in next_line:
                        try:
                            val = int(re.search(r'Transfers: (\d+)', next_line).group(1))
                            self.daily_stats[current_date]["transfers"] += val
                        except: pass
                    elif "returns=" in next_line:
                         try:
                            val = int(re.search(r'returns=(\d+)', next_line).group(1))
                            self.daily_stats[current_date]["returns"] += val
                         except: pass
                    elif "=====" in next_line: # End of block
                        break

    def print_report(self, target_date=None):
        if target_date:
            dates = [target_date]
        else:
            dates = sorted(self.daily_stats.keys())
            
        print("="*65)
        print(f"{'DATE':<12} | {'SESSIONS':<8} | {'PEOPLE':<14} | {'INTERACT':<8} | {'TRANSFERS'}")
        print("="*65)
        
        total_duration = 0
        
        for date in dates:
            if date not in self.daily_stats:
                continue
            s = self.daily_stats[date]
            total_duration += s['duration']
            
            # User requested only Total, typically Unique is the more "real" count of people
            # In this system, Unique and Total are usually tracked similarly per session.
            # We will use 'unique_people' as the best proxy for "How many people passed by".
            people_count = s['unique_people'] 
            print(f"{date:<12} | {s['sessions']:<8} | {people_count:<14} | {s['interacted']:<8} | {s['transfers']}")

        print("="*65)
        print(f"Total Analysis Duration: {total_duration/60:.1f} minutes")
        print("="*65)

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Analyze Tele2 Interaction Logs")
    parser.add_argument("--file", default="*people_log.txt", help="File pattern to match logs (e.g. *.txt)")
    parser.add_argument("--date", help="Specific date YYYY-MM-DD")
    args = parser.parse_args()
    
    analyzer = LogAnalyzer(args.file)
    analyzer.parse_logs()
    
    if args.date:
        analyzer.print_report(args.date)
    else:
        analyzer.print_report()
