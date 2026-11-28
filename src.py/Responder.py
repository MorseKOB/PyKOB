#!/usr/bin/env python3
"""
MIT License

Copyright (c) 2020-2024 PyKOB - MorseKOB in Python

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""

"""
Responder.py

Respond to messages. Also provide some scheduled feed functionality.

Connects to a wire and receives code from it. The text is monitored
for a message sent to a specified station (configured in a spec file). If
the message is for the specified station, the responder waits for the
sender to finish and then it responds with one of the configured responses.

This reads the current configuration and supports the common option flags.
A positional command line parameter specifying the path to the spec file
is required. The KOB Server wire can also be supplied on the command line.

Example:
    python Respond.py responses.mrtsfs 11

    Run `Respond` with a scheduled feed spec named 'responses.resps'
    connecting to wire 11.

"""

from pykob import config, config2, log, internet, morse
from pykob.config2 import Config
from pykob.internet import Internet
from pykob.morse import Reader, Sender
import pkappargs

import argparse
from datetime import datetime
from collections import deque
from enum import IntEnum, unique
import json
import os
from pathlib import Path
import random
import re  # RegEx
import sys
from threading import Event, Thread
import time
from time import sleep
import traceback
from typing import Optional, Sequence

COMPILE_INFO = globals().get("__compiled__")
__version__ = '1.0.4'
VERSION = __version__ if COMPILE_INFO is None else __version__ + 'c'
RESP_VERSION_TEXT = "Responder " + VERSION


LATCH_CODE = (-0x7fff, +1)  # code sequence to force latching (close)
UNLATCH_CODE = (-0x7fff, +2)  # code sequence to unlatch (open)

# ###################################################################
# 
# Utility (non-class) Functions
#
# ###################################################################

def get_first_word(text: str|None) -> str:
    # \w+ matches the first sequence of word characters (letters/digits)
    if text:
        match = re.search(r'\w+', text)
        return match.group(0) if match else ""
    return ""

def load_lookup_table(file_path: str|None) -> dict[str, str]:
    lookup = {}
    if file_path:
        with open(file_path, 'r', encoding='utf-8') as f:
            for line_num, line in enumerate(f, 1):
                # Split by whitespace: maxsplit=1 protects values that contain spaces
                tokens = line.split(maxsplit=1)
                # Skip empty lines or pure whitespace lines safely
                if not tokens:
                    continue
                # Ensure the line actually has both an ID and a Value
                if len(tokens) == 2:
                    item_id, item_value = tokens
                    lookup[item_id] = item_value.strip()
                else:
                    log.warn(f"Warning: Malformed list data in {file_path} on line {line_num}: {repr(line)}")
    return lookup

def load_common_words():  # type: () -> set[str]
    """
    Loads the training word list into a fast lookup set.
    Handles comment stripping, whitespace trimming, and forces UPPERCASE.
    """
    common_words_set = set()
    
    # 1. Dynamically find the directory where Responder.py resides
    current_dir = os.path.dirname(os.path.abspath(__file__))
    
    # 2. Build the absolute path to the dictionary file
    file_path = os.path.join(current_dir, "pykob", "data", "dictionary.txt")
    
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            for line in f:
                clean_line = line.strip()
                
                # Skip empty lines or comment lines
                if not clean_line or clean_line.startswith("#"):
                    continue
                
                # Store the word in uppercase to match Morse stream conventions
                common_words_set.add(clean_line.upper())
                
    except FileNotFoundError:
        log.error(f"Common words file not found at: {file_path}")
    return common_words_set

def values_are_different(string_list: list[str]) -> bool:
    # An empty list or single item has no mismatches
    if not string_list:
        return False
    # If the set size is greater than 1, at least one is different
    return len(set(string_list)) > 1

def word_count_is(text: str, target_count: int) -> bool:
    # split() handles trimming and multiple spaces automatically
    return len(text.split()) == target_count


# ###################################################################
# 
# Message Buffer that keeps the 'Head' and the 'Tail' Text+Spacing
# of an incoming character stream and provides a 'clean' head and
# body, the detected 'TO' and 'FROM' IDs, as well as the raw buffers.
#
# ###################################################################
class MessageBuffer:
    """
    Keep 'Head' and 'Tail' of a character stream tracking (char, spacing) tuples.
    """
    def __init__(self, head_len=50, tail_limit=120):  # (int,int,float) -> None
        self._head_len = head_len
        self._tail_limit = tail_limit
        # Standard list to hold the first x elements as (char, spacing) tuples
        self._head = []
        # Circular queue to retain the last y elements as (char, spacing) tuples
        self._tail = deque(maxlen=tail_limit)

    def append(self, ch, spacing, mode):  # type: (str,float,RespProcessor._Mode) -> None
        """Appends the decoded character and its associated timing metric."""
        # Process and append to the head buffer up to its limit as a tuple
        if mode == RespProcessor._Mode.PROC_HEAD:
            if len(self._head) < self._head_len:
                if self._head or not ch == ' ':
                    self._head.append((ch, spacing))
                    print(f"{ch}", end="", flush=True)
                
        # Append to the tail deque
        if mode == RespProcessor._Mode.PROC_TAIL:
            self._tail.append((ch, spacing))
            print(f"{ch}", end="", flush=True)

    def compute_adaptive_threshold(self) -> float:
        """
        Calculates the optimal word boundary threshold for the entire single-sender
        session. Allows the boundary to scale low enough to capture precise, high-speed
        automated transmissions.
        """
        all_tokens = list(self._head) + list(self._tail)
        
        # Lower the noise floor filter to 0.5 to catch tight, fast character spacing profiles
        session_gaps = sorted([gap for _, gap in all_tokens if 0.5 <= gap <= 8.5])
        
        # Standard American Morse default fallback if dataset is empty or too sparse
        if len(session_gaps) < 2:
            return 3.5  

        max_diff = -1.0
        threshold = 3.5
        
        # Locate the widest structural valley in the transmission timing array
        for i in range(len(session_gaps) - 1):
            gap_current = session_gaps[i]
            gap_next = session_gaps[i+1]
            
            diff = gap_next - gap_current
            if diff > max_diff:
                max_diff = diff
                threshold = gap_current + (diff / 2.0)

        # Relax guard rails: drop minimum floor down to 1.2 to protect precise senders
        return max(1.2, min(threshold, 5.0))

    def get_calibrated_text(self, threshold: float) -> str:
        """
        Deduplicates the buffer and reassembles a perfectly spaced string.
        Evaluates the timing values of both characters and explicit space primitives
        against the calibrated threshold to cleanly separate letters from word breaks.
        """
        head_list = list(self._head)
        tail_list = list(self._tail)
        all_tokens = head_list + tail_list[len(head_list):] if len(head_list) >= self._head_len else head_list

        rebuilt_text = []
        
        for char, gap in all_tokens:
            if char == ' ':
                # Only preserve an explicit space token if its duration signals a true word boundary
                if gap >= threshold:
                    rebuilt_text.append(' ')
            else:
                rebuilt_text.append(char)
                # If a regular character's trailing metric scales past the threshold,
                # inject a structural word break
                if gap >= threshold:
                    rebuilt_text.append(' ')
        # Join elements and consolidate consecutive white spaces into a single space
        return " ".join("".join(rebuilt_text).split()).strip()
    
    def parse_routing_from_text(self, calibrated_text, oid, sid):  # type: (str,str,str) -> tuple[str | None, str | None]
        """
        Extracts target routing and sender office/sine from calibrated header.
        """
        tokens = calibrated_text.split()

        # Assure that 'short_id' won't match the beginning of 'long_id'
        if len(oid) >= len(sid):
            long_id = re.escape(oid)   # e.g., "RSO"
            short_id = re.escape(sid)    # e.g., "RS"
        else:
            long_id = re.escape(sid)
            short_id = re.escape(oid)
        ids_pattern = f"(?:{long_id}|{short_id})"
        
        # Pattern that tries to find two occurrences of either of our IDs
        pattern = re.compile(rf"^.*?{ids_pattern}.*?(?P<to>{ids_pattern})\s+(?P<sender>[A-Z0-9]+)\s?")
        
        match = pattern.match(calibrated_text)
        if match:
            sender_id = match.group("sender")
            
            # Guard Clause: Handle 2x 'TO' cases (sender)
            if sender_id == sid or sender_id == oid:
                match_word_count = len(calibrated_text[:match.end()].split())
                if match_word_count < len(tokens):
                    sender_id = tokens[match_word_count].rstrip("?:!,.")
            msg_to = match.group("to")
            return msg_to, sender_id
        return None, None

    def strip_preamble_from_text(self, calibrated_text, oid, sid, dict=None):  # (str,str,str,set[str]|None) -> str
        """
        Strips the address preamble block off the calibrated text string view,
        relying on the resolved regex sender ID to split the message body.

        If `dict` (a set of words) is supplied, then words in the text must be found
        to be included.
        """
        msg_to, sender_id = self.parse_routing_from_text(calibrated_text, oid, sid)
        clean_msg = calibrated_text
        if not sender_id:
            if dict:
                clean_msg = " ".join([word for word in calibrated_text.split() if len(word) < 2 or word.rstrip("?:!,._").upper() in dict])
            else:
                clean_msg = " ".join([word for word in calibrated_text.split() if len(word.rstrip("?:!,._")) > 0])
            return clean_msg

        tokens = calibrated_text.split()
        for i, token in enumerate(tokens):
            if token.rstrip("?:!,._") == sender_id:
                clean_msg = " ".join(tokens[i + 1:])
                break
        
        # Evaluate clean_msg for being in the dictionary
        if dict:
            clean_msg = " ".join([word for word in clean_msg.split() if len(word) < 3 or word.rstrip("?:!,._").upper() in dict])
        else:
            clean_msg = " ".join([word for word in clean_msg.split() if len(word.rstrip("?:!,._")) > 0])
        return clean_msg


# ###################################################################
# 
# Morse Buffer that keeps the 'Head' and the 'Tail' Spacing of an
# incoming wire stream and provides and provides the raw buffers.
#
# ###################################################################
class MorseBuffer:
    """
    Keep 'Head' and 'Tail' of a Morse spacing stream tracking.
    """
    def __init__(self, head_len=500, tail_limit=1000):  # (int,int,float) -> None
        self._head_len = head_len
        self._tail_limit = tail_limit
        # Standard list to hold the first x spacing values
        self._head = []
        # Circular queue to retain the last y spacing values
        self._tail = deque(maxlen=tail_limit)

    def append(self, spacing):  # type: (float) -> None
        """ Appends the spacing value to both up to the Head Limit, then just the Tail. """
        # 1. Process and append to the head buffer up to its limit as a tuple
        if len(self._head) < self._head_len:
            self._head.append(spacing)
        # 2. Append to the tail deque
        self._tail.append(spacing)

    def get_head(self):  # type: () -> list[float]
        """ Return Head list """
        return self._head

    def get_tail(self):  # type: () -> deque[float]
        """ Return Tail list """
        return self._tail


# ###################################################################
# 
# Sentence Parser/Categorizer (only for 'simple' sentences)
#
# ###################################################################

class SSParser:

    """ Sentence Types """
    BLANK_T = "BLANK"
    QUESTION_T = "QUESTION"
    STATEMENT_T = "STATEMENT"

    """ Parse Components """
    ADVERBIAL_C = "Adverbial"
    COMPLEMENT_C = "Complement"
    OBJECT_C = "Object"
    SENTENCE_C = "Sentence"
    SUBJECT_C = "Subject"
    TYPE_C = "SentenceType"
    VERB_C = "Verb"

    def __init__(self):
        # Common English auxiliary and linking verbs that initiate questions
        self.question_starters_verbs = {
            "is", "am", "are", "r", "was", "were", "do", "does", "did",
            "can", "could", "will", "would", "should", "has", "have", "had"
        }
        
        # Common interrogative pronouns/adverbs
        self.question_starters_words = {
            "who", "what", "where", "when", "why", "how", "which"
        }

        self.linking_verbs = {
            "is", "am", "are", "r", "was", "were", "be", "b", "been", "being",
            "become", "becomes", "became", "seem", "seems", "seemed", "feels"
        }
        
        self.prepositions = {
            "at", "in", "on", "to", "for", "4", "with", "by", "from", "into", 
            "through", "during", "under", "over", "between", "after", "before"
        }

    def parse(self, sentence: str) -> dict:
        """
        Parses a simple sentence string into its core grammatical parts
        and determines if it is a STATEMENT or a QUESTION (or BLANK).
        """
        # Ensure lowercase matching but preserve raw text tokens
        words = sentence.strip().split()
        
        result = {
            SSParser.SENTENCE_C: sentence,
            SSParser.TYPE_C: SSParser.STATEMENT_T,  # Default assumption
            SSParser.SUBJECT_C: None,
            SSParser.VERB_C: None,
            SSParser.OBJECT_C: None,
            SSParser.COMPLEMENT_C: None,
            SSParser.ADVERBIAL_C: None
        }
        
        if not words:
            result[SSParser.TYPE_C] = SSParser.BLANK_T
            return result

        # Change our assumption from 

        # --- Detect Sentence Type (Word-Order Heuristics) ---
        first_word_lower = words[0].lower()
        
        # If it starts with a question word or a leading verb, tag as QUESTION
        if (first_word_lower in self.question_starters_words or 
                first_word_lower in self.question_starters_verbs):
            result[SSParser.TYPE_C] = SSParser.QUESTION_T

        # --- Strip Adverbials (Prepositional Phrases) ---
        core_words = list(words)
        adverbial_words = []
        for i, word in enumerate(core_words):
            if word.lower() in self.prepositions:
                adverbial_words = core_words[i:]
                core_words = core_words[:i]
                break
        if adverbial_words:
            result[SSParser.ADVERBIAL_C] = " ".join(adverbial_words)

        # --- Step 3: Parse Grammatical Components based on Sentence Type ---
        if result[SSParser.TYPE_C] == "QUESTION":
            # For inverted syntax like "Is the car fast"
            # first word = Verb, remainder contains Subject + Object/Complement
            if first_word_lower in self.question_starters_verbs:
                verb_word = words[0]
                result[SSParser.VERB_C] = verb_word
                remaining = core_words[1:]
                
                # Simple rule for subject-complement inversion:
                # The last word is usually the adjective/complement (e.g., "fast")
                if len(remaining) >= 2:
                    result[SSParser.SUBJECT_C] = " ".join(remaining[:-1])
                    if result[SSParser.VERB_C].lower() in self.linking_verbs:
                        result[SSParser.COMPLEMENT_C] = remaining[-1]
                    else:
                        result[SSParser.OBJECT_C] = remaining[-1]
                elif len(remaining) == 1:
                    result[SSParser.SUBJECT_C] = remaining[0]
            else:
                # Handle WH-questions roughly (e.g., "Who saw the car")
                result[SSParser.SUBJECT_C] = words[0]
                if len(core_words) >= 2:
                    result[SSParser.VERB_C] = core_words[1]
                if len(core_words) > 2:
                    result[SSParser.OBJECT_C] = " ".join(core_words[2:])
                    
        else:
            # Standard STATEMENT handling (Subject + Verb + Remainder)
            verb_index = -1
            for i, word in enumerate(core_words):
                if i > 0 and (word.lower() in self.linking_verbs or 
                             word.endswith("ed") or word.endswith("s") or 
                             word.lower() in ["sing", "ran", "ate", "kicked"]):
                    verb_index = i
                    break
            
            if verb_index == -1 and len(core_words) >= 2:
                verb_index = 1
            elif verb_index == -1:
                verb_index = 0

            if verb_index > 0:
                result[SSParser.SUBJECT_C] = " ".join(core_words[:verb_index])
                verb_word = core_words[verb_index]
                result[SSParser.VERB_C] = verb_word
                remaining = core_words[verb_index + 1:]
            else:
                result[SSParser.SUBJECT_C] = ""
                verb_word = core_words if core_words else None
                result[SSParser.VERB_C] = verb_word
                remaining = core_words[1:]

            if remaining:
                remainder_phrase = " ".join(remaining)
                # By checking 'isinstance', Pylance is guaranteed 'verb_word' is a string here
                if isinstance(verb_word, str) and verb_word.lower() in self.linking_verbs:
                    result[SSParser.COMPLEMENT_C] = remainder_phrase
                else:
                    result[SSParser.OBJECT_C] = remainder_phrase
                    
        return result

    def print(self, parsed_data: dict) -> None:
            print(f"Sentence: \"{parsed_data[SSParser.SENTENCE_C]}\"")
            print(f"  SentenceType: {parsed_data[SSParser.TYPE_C]}")
            for key, value in parsed_data.items():
                if key not in [SSParser.SENTENCE_C, SSParser.TYPE_C] and value is not None:
                    print(f"    {key}: {value}")
            print("-" * 40)

"""
# --- Demonstration of Usage ---
if __name__ == "__main__":
    parser = SSParser()
    # Test cases without punctuation
    test_sentences = [
        "The car is fast",
        "Is the car fast",
        "The small dog barked",
        "Did the small dog bark",
        "Who saw the car",
        "I saw the car",
        "NOW  IS  THE  TIME"
    ]
    for sentence in test_sentences:
        parsed_data = parser.parse(sentence)
        parser.print(parsed_data)
"""

class CustomHelpFormatter(argparse.HelpFormatter):
    """
    Custom Help Formatter - Used with `argparse` to strip the 'optional' argument
    brackets ('[' ']') from our positional spec-path argument. The optional
    state is due to allowing '--parsetest' or 'resp_spec_path' on the command line.

    This is used with 'argparse' as follows:
    argparse.ArgumentParser(formatter_class=CustomHelpFormatter, ...)

    """
    def _format_args(self, action, default_metavar):
        # Let the standard engine build the initial bracket string
        result = super()._format_args(action, default_metavar)
        
        # If this is our custom positional path, strip the brackets added by nargs='?'
        if action.dest == "resp_spec_path":
            if result.startswith("[") and result.endswith("]"):
                return result[1:-1]
                
        return result


# ###################################################################
# 
# Response Processor
#
# ###################################################################

class ResponseError(Exception):
    pass

class MultipleRESPConditions(ResponseError):
    pass

class RESPConditionUnknown(ResponseError):
    pass

class RESPConditionTimeInvalid(ResponseError):
    pass

class RESPConditionPeriodInvalid(ResponseError):
    pass

class RESPConditionMultipleMsgMsgsEntries(ResponseError):
    pass

class RESPConditionMsgsNotList(ResponseError):
    pass

class RESPControlInvalid(ResponseError):
    pass

class RESPSpecInvalid(ResponseError):
    pass


class _RESPSpecOp:
    """
    Internal class to contain a Responder Spec and operation history.

    Contains:
        condition   - The condition that triggers the feed
        isresp      - True if the condition is a Response type
        time        - The time/period specified for the condition
        msg         - A single message (if a single one was specified)
        msgs        - A list of messages (if multiple were specified, used randomly)
        --------
        last_dt     - The date-time of the last transmission
    """

    def __init__(self, spec):  # type: (dict[str,Any]) -> None
        self._condition = None      # type: RespProcessor._CondOp|None
        self._isresp = False        # type: bool
        self._time = None           # type: int|None
        self._period = None         # type: int|None
        self._msg = None            # type: str|None
        self._msgs = None           # type: list[str]|None
        self._last_activity = -1    # type: int
        self._last_dt = -1          # type: int
        #
        for key, value in spec.items():
            if (key in [
                    RespProcessor._CondOp.at.name,
                    RespProcessor._CondOp.at_ii.name,
                    RespProcessor._CondOp.when_i.name,
                    RespProcessor._CondOp.idle.name,
                    RespProcessor._CondOp.resp.name,
                    RespProcessor._CondOp.resp_tts.name,
                    RespProcessor._CondOp.resp_b.name,
                    RespProcessor._CondOp.resp_b_tts.name,
                    RespProcessor._CondOp.resp_q.name,
                    RespProcessor._CondOp.resp_q_tts.name,
                    RespProcessor._CondOp.resp_s.name,
                    RespProcessor._CondOp.resp_s_tts.name
                    ]):
                if self._condition is not None:
                    raise MultipleRESPConditions("Resp condition {} already set when condition {} was encountered in spec.".format(self._condition, value))
                self._condition = RespProcessor._CondOp[key]
                if self._condition in [
                    RespProcessor._CondOp.idle,
                    RespProcessor._CondOp.resp,
                    RespProcessor._CondOp.resp_tts,
                    RespProcessor._CondOp.resp_b,
                    RespProcessor._CondOp.resp_b_tts,
                    RespProcessor._CondOp.resp_q,
                    RespProcessor._CondOp.resp_q_tts,
                    RespProcessor._CondOp.resp_s,
                    RespProcessor._CondOp.resp_s_tts
                ]:
                    if self._condition is not RespProcessor._CondOp.idle:
                        self._isresp = True
                    try:
                        self._period = int(value)
                        if self._period < 1 or self._period >= 86400:
                            raise RESPConditionPeriodInvalid("Resp spec period value {} is not valid. Period must be 0 < p < 86,400 (24hrs).".format(self._period))
                    except ValueError as ex:
                        raise RESPConditionPeriodInvalid("Resp spec period specified is invalid {}. Must be an integer. Error: {}".format(value, ex))
                else:
                    try:
                        self._time = int(value)
                        if self._time < 0 or self._time > 2359:
                            raise RESPConditionPeriodInvalid("Resp spec time value {} is not valid. Time must be 0 <= p < 2400.".format(self._time))
                    except ValueError as ex:
                        raise RESPConditionPeriodInvalid("Resp spec time specified is invalid {}. Must be an integer. Error: {}".format(value, ex))
            elif key == "msg":
                if self._msg is not None or self._msgs is not None:
                    raise RESPConditionMultipleMsgMsgsEntries("Only a single 'msg' or 'msgs' entry is allowed in a Resp spec.")
                self._msg = value
            elif key == "msgs":
                if self._msg is not None or self._msgs is not None:
                    raise RESPConditionMultipleMsgMsgsEntries("Only a single 'msgs' or 'msg' entry is allowed in a Resp spec.")
                if not isinstance(value, list):
                    raise RESPConditionMsgsNotList("The Resp spec 'msgs' value must be a list of two or more message strings.")
                self._msgs = list()
                for v in value:
                    self._msgs.append(str(v))
                pass
            else:
                raise RESPConditionUnknown("Unknown Resp condition '{}'".format(key))
            pass
        # Adjust the last time sent and activity
        self._last_activity = int(time.time()//60)
        if self._time is not None:
            t0 = time.localtime()
            now_mins = t0.tm_hour*60 + t0.tm_min  # current time (min)
            tMsg = 60*(self._time//100) + (self._time%100)  # time to send message
            if tMsg < now_mins:
                # Trigger time is in the past for today. Indicate that we've sent.
                self._last_dt = now_mins
        return

    def __str__(self):
        s = ""
        if self._condition == RespProcessor._CondOp.idle:
            s = "When idle for {} seconds, send: ".format(self._period)
        elif self._condition == RespProcessor._CondOp.at:
            s = "At {} o'clock, send: ".format(self._time)
        elif self._condition == RespProcessor._CondOp.at_ii:
            s = "At {} o'clock, if idle, send: ".format(self._time)
        elif self._condition == RespProcessor._CondOp.when_i:
            s = "When idle at/after {} o'clock, send ".format(self._time)
        elif self._condition == RespProcessor._CondOp.resp:
            s = "Respond regardless, after waiting {} seconds. Send: ".format(self._period)
        elif self._condition == RespProcessor._CondOp.resp_tts:
            s = "Respond if to this station, after waiting {} seconds. Send: ".format(self._period)
        elif self._condition == RespProcessor._CondOp.resp_b:
            s = "Respond if message is blank, after waiting {} seconds. Send: ".format(self._period)
        elif self._condition == RespProcessor._CondOp.resp_b_tts:
            s = "Respond if to this station and message is blank, after waiting {} seconds. Send: ".format(self._period)
        elif self._condition == RespProcessor._CondOp.resp_q:
            s = "Respond if a question, after waiting {} seconds. Send: ".format(self._period)
        elif self._condition == RespProcessor._CondOp.resp_q_tts:
            s = "Respond if to this station and a question, after waiting {} seconds. Send: ".format(self._period)
        elif self._condition == RespProcessor._CondOp.resp_s:
            s = "Respond if a statement, after waiting {} seconds. Send: ".format(self._period)
        elif self._condition == RespProcessor._CondOp.resp_s_tts:
            s = "Respond if to this station and a statement, after waiting {} seconds. Send: ".format(self._period)
        else:
            s = "Not sure what we are doing!!! "
        if self._msg is not None:
            s += self._msg
        elif self._msgs is not None:
            s += "One of; "
            s += ", ".join(self._msgs)
        return (s)

    def __repr__(self):
        return self.__str__()

    @property
    def condition(self):  # type: () -> (RespProcessor._CondOp | None)
        return self._condition

    @property
    def is_resp_type(self):  # type: () -> bool
        return self._isresp

    @property
    def last_activity(self):  # type: () -> int
        return self._last_activity
    @last_activity.setter
    def last_activity(self, t):  # type: (int) -> None
        self._last_activity = t
        return

    @property
    def last_dt(self):  # type: () -> int
        return self._last_dt
    @last_dt.setter
    def last_dt(self, dt):  # type: (int) -> None
        self._last_dt = dt
        return

    @property
    def msg(self):  # type: () -> str|None
        return self._msg

    @property
    def msgs(self):  # type: () -> list[str]|None
        return self._msgs

    @property
    def period(self):  # type: () -> int|None
        return self._period

    @property
    def time(self):  # type: () -> int|None
        return self._time

class RespProcessor:
    """
    Loads and parses a Resp Spec to create a definition of what needs
    to be sent and at what times or after what periods.

    Methods are provided that need to be called as activity occurs such that
    the class knows when the wire is idle, and how long it has been idle.

    A method is also provided that needs to be called regularly so the
    current time can be checked to see if something needs to be sent.

    The format of a spec is as follows (example):
    {
        "specs": [
            {
                "resp_s_tts":5,
                "msgs":[
                    "~ HELLO «FSID», I FIND «SUBJECT» INTERESTING. +",
                    "~ HI «FSID:LOOKUP» +"
                ]
            },
            {
                "resp_q":4,
                "msg":"~ HI «FSID» I WONDERED IF «SUBJECT» «VERB» «COMPLEMENT».  +"
            },
            {
                "resp_b":8,
                "msgs":[
                    "~ HI «FOID1:LOOKUP», U THERE? +",
                    "~ «FOID1:LOOKUP», WERE YOU GOING TO CHIME IN? +"
                ]
            },
            {
                "at":815,
                "msg":"~ ES ON +     ~ OK ES +"
            },
            {
                "at_ii":1310,
                "msg":"~ ES CHECKING IN +     ~ OK ES +"
            },
            {
                "when_i":1310,
                "msg":"~ ES CHECKING IN +     ~ OK ES +"
            },
            {
                "idle":15,
                "msgs":[
                    "~ «$STN_NAME» SEEING WHO IS THERE. = OK «$STN_NAME» +",
                    "~ «$STN_NAME» INVITING YOU TO JOIN IN. = OK «$STN_NAME» +",
                    "~ «$STN_NAME» WELCOME TO OUR WIRE. = «P3.2» WE HOPE YOU ARE ENJOYING YOURSELF. OK «$STN_NAME» +",
                    "~ «$STN_NAME» PLEASE COME VISIT «$SITE_NAME» AND SEE US IN ACTION. = OK «$STN_NAME» +"
                ]
            }
        ]
    }

    The value of specs is an array/list with a condition and a time or period and a msg with a text_string or a msgs with an array/list of text_strings.
    condition is one of:
    at : Sends a message at a specified time. The message will be sent no matter what (it will break in if the wire is currently active).
    at_ii : Send a message at a specified time if the wire is idle. If the wire is active, the message will not be sent.
    when_i : Send a message as soon as the wire is idle at, or as soon after, the specified time.
    idle : Send a message if the wire is idle for the specified period (seconds).
    resp: Respond to a message (doesn't matter what type or to whom)
    resp_tts: Respond to a message if the message was directed to this station. The station directed to is the first three IDs (sines) received.
    resp_b: Respond to a blank message. If the last message was blank this will respond with a message.
    resp_b_tts: Respond to a blank message if the message was directed to this station. See: `resp_tts`
    resp_q: Respond to a question. If the last message was a question this will respond with a message.
    resp_q_tts: Respond to a question if the message was directed to this station. See: `resp_tts`
    resp_s: Respond to a statement. If the last message was a statement this will respond with a message.
    resp_s_tts: Respond to a statement if the message was directed to this station. See: `resp_tts`
    
    time: 24-Hour Hour+Minute value.
    period: Duration in seconds 
        For the 'resp' conditions, this is how long to wait while the line is idle before responding.
        For 'idle', this is how long the line must be idle before sending a message

    msg : A single text_string containing the message to be sent.
    msgs : Array/list of text_string values. One of the messages will be used at random when a message is to be sent.

    The text_string can include plain text, or the following special characters/sequences:
    '~' : Opens the key (same as keyboard sending)
    '+' : Closes the key (same as keyboard sending)
    «ctrl» : Control value, which is one of: 
        ('«' is Unicode U+00AB and '»' is Unicode U+00BB)
      $env_var : Replaced with the value of the environment variable env_var
      Pseconds : Pause the given number of seconds (the value after the 'P', can be fractional)
      -- TOKENS --
      OOID : Replaced with Our (full) Office ID (from the configuration/command line)
      OSID : Replaced with Our (short) ID/Sine (from the command line)
      -- additional TOKENS for 'resp' messages (not valid in other messages) --
      FOID : Office ID of the sender ('from' as indicated by the wire)
      FOID1 : The first component of the sender Office ID ('from' as indicated by the wire)
      FSID : Short ID/Sine of the sender ('from' as received in the message)
      SENTENCE : The sentence received
      ADVERBIAL = The Adverb in the sentence
      COMPLEMENT = The Complement in the sentence
      OBJECT : The Object in the sentence
      SUBJECT = The Subject in the sentence
      TYPE : The sentence Type (BLANK/QUESTION/STATEMENT)
      VERB : The Verb in the sentence
    
    The TOKENS: 'OOID', 'OSID', 'FOID', 'FOID1', 'FSID' support appending ':LOOKUP'.
    Appending ':LOOKUP' will attempt to look the ID/Sine up in 'ID Name' table and use the
    Name rather than the ID/Sine if found.    

    """

    RESPONSE_SPEC_EXT = ".resps"

    SPECS_KEY = "specs"
    #
    AT_KEY = "at"
    AT_IF_IDLE_KEY = "at_ii"
    WHEN_IDLE_KEY = "when_i"
    IDLE_KEY = "idle"
    #
    MSG_KEY = "msg"
    MSGS_KEY = "msgs"
    #
    CTRL_VAL_START_CHAR = '\u00AB'  # Unicode character: «
    CTRL_VAL_END_CHAR = '\u00BB'    # Unicode character: »
    CTRL_VAL_ENV_VAR_START = '$'    # Environment variables are specified by '$'
    CTRL_VAL_PAUSE_VAR_START = 'P'  # Pause 4.2 seconds example: "P4.2"
    CTRL_TOKEN_OOID = "OOID"        # Our (full) Office ID
    CTRL_TOKEN_OSID = "OSID"        # Our (short) Office ID (Sine)
    CTRL_TOKEN_FOID = "FOID"        # From (full) Office ID
    CTRL_TOKEN_FOID1 = "FOID1"      # 1st component of from (full) Office ID
    CTRL_TOKEN_FSID = "FSID"        # From (short) ID/Sine
    CTRL_TOKEN_SENTENCE = "SENTENCE" # The sentence from the message
    CTRL_TOKEN_ADVERBIAL = "ADVERBIAL" # The adverb from the message
    CTRL_TOKEN_COMPLEMENT = "COMPLEMENT" # The complement from the message
    CTRL_TOKEN_OBJECT = "OBJECT"    # The object from the message
    CTRL_TOKEN_SUBJECT = "SUBJECT"  # The subject from the message
    CTRL_TOKEN_TYPE = "TYPE"        # The type from the message
    CTRL_TOKEN_VERB = "VERB"        # The verb from the message

    @unique
    class _CondOp(IntEnum):
        at = 1
        at_ii = 2
        when_i = 3
        idle = 4
        resp = 5
        resp_tts = 6
        resp_b = 7
        resp_b_tts = 8
        resp_q = 9
        resp_q_tts = 10
        resp_s = 11
        resp_s_tts = 12

    @unique
    class _Mode(IntEnum):
        COLLECTING = 1
        COLLECTED = 2
        PROCESSING = 3
        PROC_HEAD = 4
        PROC_TAIL = 5
        RESPONDING = 6
        IGNORE = 7
        SENT = 8
    
    @staticmethod
    def add_ext_if_needed(s: str) -> str:
        """
        Add the Response spec file extension if needed.

        Adds '.resps' to the string argument if it doesn't already end with it.
        """
        if s and not s.endswith(RespProcessor.RESPONSE_SPEC_EXT):
            return (s + RespProcessor.RESPONSE_SPEC_EXT)
        return s

    def __init__(self, oid, sid, resp_spec_path, id_names, code_type, morse_sender, code_char_send_callback, shutdown_event):  # type (str, Path|None, dict[str, str], config.CodeType, Sender, Callable, Event) -> None
        self._oid = oid
        self._sid = sid
        self._resp_spec_path = resp_spec_path
        self._id_names = id_names
        self._code_type = code_type
        self._morse_sender = morse_sender
        self._code_char_send = code_char_send_callback
        self._shutdown: Event = shutdown_event
        self._spec_ops = list()  # type: list[_RESPSpecOp]
        #
        self._common_words = load_common_words()
        self._mode = RespProcessor._Mode.IGNORE
        self._morse_buf = MorseBuffer()
        self._msg_buf = MessageBuffer()
        self._msg_from = None
        self._msg_is_to_us = False
        self._msg_to = None
        self._sndr_oid = None  # type: str|None
        self._re_ctrlval = re.compile("^([^»]*)(»)")
        self._re_mwchar = re.compile("^[A-Z0-9 ]+$")

        self._load_specs()
        self._ss_parser = SSParser()
        self._msg_parsed = self._ss_parser.parse("")
        #
        return


    def _load_specs(self):  # type: () -> None
        if self._resp_spec_path:
            specs = None
            jd = None
            with open(self._resp_spec_path, 'r', encoding="utf-8") as fp:
                jd = json.load(fp)
            if jd:
                specs = jd[RespProcessor.SPECS_KEY]
            if specs:
                self._spec_ops = list()
                for spec in specs:
                    self._spec_ops.append(_RESPSpecOp(spec))
                pass
            pass
        return

    def _send_msg_from_spec(self, spec):  # type: (_RESPSpecOp) -> None
        """
        Send the message if there is a single one, or randomly send one of the
        list of messages from the spec.
        """
        template = None
        if spec.msg is not None:
            template = spec.msg
        elif spec.msgs is not None:
            template = random.choice(spec.msgs)
        if template is not None and len(template) > 0:
            # Generate the context for processing
            context = {
                # -- Global Session Tokens --
                self.CTRL_TOKEN_OOID: self._oid,
                self.CTRL_TOKEN_OSID: self._sid,
                # -- Sender/To Identification (From the Wire/Message) --
                self.CTRL_TOKEN_FOID: self._sndr_oid,
                self.CTRL_TOKEN_FOID1: get_first_word(self._sndr_oid),
                self.CTRL_TOKEN_FSID: self._msg_from,
                # -- Parsed Sentence Components --
                self.CTRL_TOKEN_SENTENCE: self._msg_parsed[SSParser.SENTENCE_C],
                self.CTRL_TOKEN_TYPE: self._msg_parsed[SSParser.TYPE_C],
                self.CTRL_TOKEN_SUBJECT: self._msg_parsed[SSParser.SUBJECT_C],
                self.CTRL_TOKEN_VERB: self._msg_parsed[SSParser.VERB_C],
                self.CTRL_TOKEN_OBJECT: self._msg_parsed[SSParser.OBJECT_C],
                self.CTRL_TOKEN_ADVERBIAL: self._msg_parsed[SSParser.ADVERBIAL_C],
                self.CTRL_TOKEN_COMPLEMENT: self._msg_parsed[SSParser.COMPLEMENT_C]
            }
            msg = self._create_message(template, context, self._id_names)
            log.debug(f"{msg}", 2, dt="")
            self._send_message(msg, template)
        return

    def _update_specs_last_access(self):  # type: () -> None
        # Get current time now
        now = datetime.now()
        now_secs = int((now.hour * 3600) + (now.minute * 60) + now.second)
        for spec in self._spec_ops:
            if spec.condition == RespProcessor._CondOp.idle or spec.is_resp_type:
                spec.last_activity = now_secs
            pass
        return
    
    CANCEL_MARKER = "\x18"  # 'CAN' Used if a token doesn't have a value, for clean removal
    PAUSE_MARKER = "\x11"  # 'DC1' Used to indicate a pause. It will be followed by a float.
    TOKEN_PATTERN = re.compile(r'«(?P<name>[\w\$]+)(?:(?P<lookup>:LOOKUP))?»')
    def _create_message(self, message_template, context, name_table):
        # Inner helper function handles ONE token match at a time
        def replacer(match):
            token_name = match.group("name")
            has_lookup = bool(match.group("lookup"))
            # 1. Environment Variables
            if token_name.startswith("$"):
                return os.environ.get(token_name[1:]) or self.CANCEL_MARKER
            # 2. Pauses (preserve them exactly as-is for the hardware driver)
            if token_name.startswith("P"):
                return self.PAUSE_MARKER + token_name[1:] + " "
            # 3. Contextual Components (Subject, Object, FSID, etc.)
            value = context.get(token_name, "")
            # 4. Handle Lookups
            if has_lookup and value:
                return name_table.get(value, value)
            return value if value else self.CANCEL_MARKER

        # Pass 1: Replace all tokens. Missing ones become the GHOST_MARKER
        raw_msg = self.TOKEN_PATTERN.sub(replacer, message_template)
        # 2. Clean up the cancel markers and a possible trailing space
        # \x18  = Matches the literal CAN control character
        # \s?   = Matches zero or one trailing whitespace characters
        cleaned_msg = re.sub(rf"{self.CANCEL_MARKER}\s?", "", raw_msg)
        return cleaned_msg

    def _send_message(self, msg, template):  # type: (str,str) -> None
        """
        Send a message from the Resp Spec as though it was from an operator.
        """
        try:
            # for ch in msg:  // Can't use because of need to pull in pause value
            i = 0
            while i < len(msg):
                ch = msg[i]
                if ch == self.PAUSE_MARKER:
                    # Pull in the value
                    i += 1
                    pv = msg[i:].split(' ', 1)[0]
                    i += len(pv) + 1  # Skip the value and the added space
                    d = 0.0
                    try:
                        d = float(pv)
                    except ValueError as ex:
                        raise RESPControlInvalid("Invalid Pause value '{}' in template: '{}'  Error: {}".format(pv, template, ex))
                    self._shutdown.wait(d)
                    continue
                else:
                    i += 1
                code = self._morse_sender.encode(ch)
                self._code_char_send(code, ch)
        except Exception as ex:
            log.warn("<<< Resp sender encountered an error on message: '{}'  Error: {}".format(msg, ex))
            raise
        return

    def _reader_callback(self, char, spacing):  # type: (str, float) -> None
        """
        Called by our Reader as it decodes code.
        """
        halfSpaces = min(max(int(2 * spacing + 0.5), 0), 10)
        fullSpace = False
        if halfSpaces > 0:
            halfSpaces -=1
        if halfSpaces >= 2:
            fullSpace = True
            halfSpaces = (halfSpaces - 1) // 2
        if fullSpace or halfSpaces > 0:
            self._msg_buf.append(" ", spacing, self._mode)
            spacing = 0
        self._msg_buf.append(char, spacing, self._mode)
        return

    def code_received(self, code):
        self._morse_buf.append(code)

    def exit(self):  # type () -> None
        return
    
    def process(self, wire_active):  # type: (bool) -> None
        """
        Process specs based on the message state, current time, and wire state.

        This MUST BE CALLED REGULARLY by the main code flow to allow Resp
        conditions to be checked to see if any messages need to be sent.

        Param wire_active indicates if a remote station is currently active on the wire.
        """
        #
        # Run through the specs and see if the condition is met.
        for spec in self._spec_ops:
            if spec.is_resp_type:  # This is a response, see if we have a complete message
                if self._mode is RespProcessor._Mode.COLLECTED or self._mode is RespProcessor._Mode.RESPONDING:
                    # Yes. See if it meets the criteria
                    #  Work from the most specific to the most generic
                    if spec.condition in [
                        RespProcessor._CondOp.resp_s_tts,
                        RespProcessor._CondOp.resp_q_tts,
                        RespProcessor._CondOp.resp_b_tts,
                        RespProcessor._CondOp.resp_tts
                    ]:
                        # Requires that the message be directed 'To This Station'
                        # See if at least one of the 'TO' words is our SID or OID1
                        if not self._msg_is_to_us:
                            continue  # The message wasn't to us, so the condition isn't met
                    # The message was to us or we don't care who it is to
                    #  See if the type matches
                    respond = False
                    if (spec.condition is RespProcessor._CondOp.resp_s or spec.condition is RespProcessor._CondOp.resp_s_tts):
                        if (self._msg_parsed[SSParser.TYPE_C] is not SSParser.STATEMENT_T):
                            continue  # We want a statement and the message isn't one
                    elif (spec.condition is RespProcessor._CondOp.resp_q or spec.condition is RespProcessor._CondOp.resp_q_tts):
                        if (self._msg_parsed[SSParser.TYPE_C] is not SSParser.QUESTION_T):
                            continue  # We want a question and the message isn't one
                    elif (spec.condition is RespProcessor._CondOp.resp_b or spec.condition is RespProcessor._CondOp.resp_b_tts):
                        if (self._msg_parsed[SSParser.TYPE_C] is not SSParser.BLANK_T):
                            continue  # We want a blank message and the message isn't blank
                    # If we've made it here it means that we should respond...
                    if self._mode == RespProcessor._Mode.COLLECTED:
                        log.debug("Responding with: ", 2, dt="")
                        self._mode = RespProcessor._Mode.RESPONDING
                    # But we might need to wait for some idle time
                    if spec.period is not None:
                        # Get current time now
                        now = datetime.now()
                        now_secs = int((now.hour * 3600) + (now.minute * 60) + now.second)
                        dt = now_secs - spec.last_activity
                        log.debug(f"DT:{dt} NOW:{now_secs} LAST:{spec.last_activity} PERIOD:{spec.period} COND:{spec.condition}", 6, dt="")
                        if dt >= spec.period:
                            self._mode = RespProcessor._Mode.SENT
                            self._send_msg_from_spec(spec)
                            log.debug("-" * 40, 2, dt="")
                        pass
                    pass
                pass
            pass
            if spec.time is not None:   # If the spec has a time see if now is the time to do something
                tMsg = int((60*(spec.time//100) + (spec.time%100)) * 60)  # time to send message
                # Get current time now
                now = datetime.now()
                now_secs = int((now.hour * 3600) + (now.minute * 60) + now.second)
                if now_secs < tMsg and spec.last_dt >= 0:
                    # It is before the trigger time for today, yet the last sent time is set...
                    # Reset the last sent time for today.
                    self._last_dt = -1
                    continue
                if now_secs >= tMsg:   # Now could be the time
                    if spec.last_dt < 0:    # The operation has not yet been performed
                        if spec.condition == RespProcessor._CondOp.at:
                            # 'AT' Sends now, regardless of other activity.
                            spec.last_dt = now_secs  # Mark as done
                            self._send_msg_from_spec(spec)
                        elif spec.condition == RespProcessor._CondOp.at_ii:
                            # 'AT If Idle' Sends now, if the wire is idle, otherwise it is skipped.
                            spec.last_dt = now_secs  # Mark as done (even if we don't send)
                            if not wire_active:
                                self._send_msg_from_spec(spec)
                        elif spec.condition == RespProcessor._CondOp.when_i:
                            # 'When Idle' will send as soon as the wire is idle
                            if not wire_active:
                                self._send_msg_from_spec(spec)
                                spec.last_dt = now_secs
                        pass
                    pass
                pass
            elif spec.period is not None and not spec.is_resp_type:  # If the spec has a period, see if it has been long enough.
                # Get current time now
                now = datetime.now()
                now_secs = int((now.hour * 3600) + (now.minute * 60) + now.second)
                dt = now_secs - spec.last_activity
                if dt >= spec.period:
                    self._send_msg_from_spec(spec)
                    spec.last_activity = now_secs
                pass
            pass
        if self._mode is RespProcessor._Mode.COLLECTED:
            # If we get here it means we checked all the 'respond' specs and none matched
            log.debug("Not responding.", 2)
            log.debug("-" * 40, 2)
            self._mode = RespProcessor._Mode.IGNORE
        pass
        return

    def print_conditions(self, lead_in):  # (str) -> None
        if not self._spec_ops:
            log.debug("{}No operations specified!".format(lead_in))
        else:
            for spec in self._spec_ops:
                log.debug("{}{}".format(lead_in, spec))
        return

    def _process_buffer(self):
        """
        Processes the single-sender message stream. Guarantees a 3-tuple return
        to support 'BLANK' message conditions and prevent thread unpacking crashes.
        """
        # SSParser handles an empty string by mapping it to a BLANK type specification
        parsed_blank = self._ss_parser.parse("")
        msg_buffer = self._msg_buf
        try:
            # 1. Run the dynamic timing calibration pass across the token buffer
            calibrated_threshold = msg_buffer.compute_adaptive_threshold()
            calibrated_text = msg_buffer.get_calibrated_text(calibrated_threshold)

            # Handle blank/empty string immediately if the token extraction is clean air
            if not calibrated_text or not calibrated_text.strip():
                return None, None, parsed_blank

            # 2. Extract dynamic routing targets and the transmitting station callsign
            routing_meta, sender_id = msg_buffer.parse_routing_from_text(
                calibrated_text, 
                oid=self._oid, 
                sid=self._sid
            )

            # 3. Strip the address preamble block to isolate the core message body
            # (Passing your common_words spelling dictionary sieve if configured)
            cleaned_body = msg_buffer.strip_preamble_from_text(
                calibrated_text, 
                oid=self._oid, 
                sid=self._sid
            )

            # Handle BLANK message condition safely if stripping leaves an empty sentence
            if not cleaned_body or not cleaned_body.strip():
                return sender_id, routing_meta, parsed_blank

            # 4. Map valid text via the rule-based sentence parser
            parsed_sentence = self._ss_parser.parse(cleaned_body)
            return sender_id, routing_meta, parsed_sentence

        except Exception as e:
            log.error(f"Problem processing incoming message buffer: {str(e)}")
            return None, None, parsed_blank

    def sender_closed(self):  # () -> None
        """
        Sender closed their key. See if we collected anything and 
        generate a response if appropriate.
        """
        self._update_specs_last_access()
        #
        # Process the received code until a consistent speed is detected.
        log.debug("-" * 40)
        self._mode = RespProcessor._Mode.PROCESSING
        reader = None
        try:
            reader = morse.Reader(
            wpm=22,
            cwpm=22,
            codeType=self._code_type,
            callback=None,  # We don't want any data from these initial passes
            decode_at_detected=True
            )
            i = 0
            ldwpm = 0
            speed_matched = 0
            head_code = self._morse_buf.get_head()
            tail_code = self._morse_buf.get_tail()
            print("Detecting speed: ", end=",", flush=True)
            while i < 10:
                for code in head_code:
                    reader.decode(code, use_flusher=False)
                reader.flush()
                for code in tail_code:
                    reader.decode(code, use_flusher=False)
                reader.flush()
                dwpm = reader.detected_wpm
                print(f"{dwpm}", sep="", end=",", flush=True)
                if ldwpm == dwpm:
                    speed_matched += 1
                ldwpm = dwpm
                if speed_matched > 3:
                    break
            print(f"\nDetected: {ldwpm}", flush=True)
            #
            # The reader has sunk onto the code speed (or we've tried),
            # decode the code
            # 
            reader.setCallback(self._reader_callback)
            self._mode = RespProcessor._Mode.PROC_HEAD
            log.debug("HEAD: ", 2)
            for code in head_code:
                reader.decode(code, use_flusher=False)
            reader.flush()
            self._mode = RespProcessor._Mode.PROC_TAIL
            log.debug("\nTAIL: ", 2)
            for code in tail_code:
                reader.decode(code, use_flusher=False)
            reader.flush()
        finally:
            if reader:
                reader.exit()
        # Process the message buffer
        detected_sender, msg_to, parsed_sentence = self._process_buffer()
        # See if the buffer is directed to us and, if so, get the sender
        if detected_sender:
            # Match found! Log the sender identity to our session attributes
            self._msg_from = detected_sender
            self._msg_to = msg_to
            self._msg_is_to_us = True
        else:
            # General overhearing or follow-on message
            # Set the from ID/Sine based on the wire ID of the from station
            self._msg_from = get_first_word(self._sndr_oid)
            self._msg_to = None
        # Optimize filter metrics and grab the body for the SSParser
        self._msg_parsed = parsed_sentence
        log.debug(f"TO: {msg_to} (to us: {self._msg_is_to_us})", 2, dt="")
        log.debug(f"FROM: {self._msg_from}", 2, dt="")
        log.debug(f"Message: \"{self._msg_parsed[SSParser.SENTENCE_C]}\"", 2, dt="")
        log.debug(f"  Type: {self._msg_parsed[SSParser.TYPE_C]}", 2, dt="")
        for key, value in self._msg_parsed.items():
            if key not in [SSParser.SENTENCE_C, SSParser.TYPE_C] and value is not None:
                log.debug(f"    {key}: {value}", 2, dt="")
        # Indicate that the message has been collected
        self._mode = RespProcessor._Mode.COLLECTED
        return
    
    def sender_opened(self, sndr_oid):  # (str) -> None
        self._sndr_oid = sndr_oid
        self._morse_buf = MorseBuffer()
        self._msg_buf = MessageBuffer()
        self._msg = None
        self._msg_from = None
        self._msg_to = None
        self._msg_is_to_us = False
        self._msg_parsed = self._ss_parser.parse("")
        if self._mode not in [RespProcessor._Mode.IGNORE,RespProcessor._Mode.SENT]:
            log.debug("Cancelled", 2)
            log.debug("-" * 40, 2)
        self._mode = RespProcessor._Mode.COLLECTING
        log.debug("Collecting message from: {}".format(sndr_oid))
        return
    
    def shutdown(self): # type: () -> None
        pass
        return

# ###################################################################
# 
# Morse Receive and Transmit Controller
#
# ###################################################################

class _MrtcOptions:
    """
    Non-Config options passed in to MrtCtrl
    """
    def __init__(
            self,
            sender_dt: bool = False,
    ) -> None:
        self.sender_dt = sender_dt

class MrtCtrl:
    """
    Morse Receive & Transmit Controller.

    Receive from a wire, run the Responder, Send to a wire.
    """
    def __init__(
        self,
        app_name_version: str,
        wire: int,
        cfg: Config,
        oid: str,
        sid: str,
        sender_dt: bool,
        resp_spec_path: str|None = None,
        id_names_path: str|None = None
    ) -> None:
        self._app_name_version = app_name_version
        self._wire: int = wire
        self._cfg: Config = cfg
        self._oid: str = oid
        self._oid1: str = get_first_word(oid)
        self._sid: str = sid
        self._sender_dt: bool = sender_dt
        self._shutdown: Event = Event()
        self._fst_stop: Event = Event()
        self._kbt_stop: Event = Event()
        self._prt_stop: Event = Event()
        self._closed: Event = Event()

        if not resp_spec_path:
            raise RESPSpecInvalid("Spec path missing")
        self._resp_spec_path = RespProcessor.add_ext_if_needed(resp_spec_path.strip())
        self._resp_proc = None

        self._id_names_path = id_names_path
        self._id_names = load_lookup_table(self._id_names_path)
        self._internet: Optional[Internet] = None
        self._sender: Optional[Sender] = None

        self._connected = False
        self._inet_breakin_open_cnt = 0        # Track consecutive Open count to break in to open wire
        self._internet_station_active = False  # True if a remote station has the wire open
        self._our_office_id = cfg.station if not cfg.station is None else ""
        self._sender_current = ""

        self._exit_status = 1

        return

    def exit(self):
        if not self._closed.is_set():
            self._closed.set()
            log.debug("\nClosing...")
            self._shutdown.set()
            sleep(0.3)
            log.debug("MrtCtrl.exit - 1", 3)
            self.shutdown()
            log.debug("MrtCtrl.exit - 2", 3)
            inet = self._internet
            if inet:
                log.debug("MrtCtrl.exit - 3a", 3)
                inet.exit()
                log.debug("MrtCtrl.exit - 3b", 3)
            rspndr = self._resp_proc
            if rspndr:
                log.debug("MrtCtrl.exit - 4a", 3)
                rspndr.exit()
                log.debug("MrtCtrl.exit - 4b", 3)
            sndr = self._sender
            if sndr:
                log.debug("MrtCtrl.exit - 5a", 3)
                sndr.exit()
                log.debug("MrtCtrl.exit - 5b", 3)
        return

    def main_loop(self):
        self._print_start_info()
        if not self._wire == 0:
            if self._internet:
                self._internet.connect(self._wire)
                self._connected = True
        self._shutdown.wait(0.5)
        loop = 0
        try:
            #
            while not self._shutdown.is_set():
                if (loop % 200 == 0):
                    log.debug("Main loop: {}".format(loop), 3, dt="")
                if self._resp_proc:
                    try:
                        if (loop % 200 == 0):
                            log.debug(" RespProc.process", 3, dt="")
                        self._resp_proc.process(self._internet_station_active)
                    except Exception as ex:
                        log.warn("Error encountered (continuing): {}".format(ex))
                        log.debug(traceback.format_exc(), 3)
                        self._set_virtual_closer_closed(True)
                self._shutdown.wait(0.05)  # Loop while background threads take care of 'stuff'
                loop += 1
        except KeyboardInterrupt:
            raise
        finally:
            self.exit()
        return

    def shutdown(self):
        log.debug("MrtCtrl.shutdown - 1", 3)
        self._set_virtual_closer_closed(True)
        self._shutdown.set()
        log.debug("MrtCtrl.shutdown - 2", 3)
        inet = self._internet
        if inet:
            log.debug("MrtCtrl.shutdown - 3a", 3)
            inet.shutdown()
            log.debug("MrtCtrl.shutdown - 3b", 3)
        rspndr = self._resp_proc
        if rspndr:
            log.debug("MrtCtrl.shutdown - 4a", 3)
            rspndr.shutdown()
            log.debug("MrtCtrl.shutdown - 4b", 3)
        sndr = self._sender
        if sndr:
            log.debug("MrtCtrl.shutdown - 5a", 3)
            sndr.shutdown()
            log.debug("MrtCtrl.shutdown - 5b", 3)
        return

    def start(self):
        self._internet = internet.Internet(
            officeID=self._our_office_id,
            code_callback=self._from_internet,
            appver=self._app_name_version,
            server_url=self._cfg.server_url,
            err_msg_hndlr=log.warn
        )
        self._internet.monitor_sender(self._handle_sender_update) # Set callback for monitoring current sender
        self._sender = morse.Sender(
            wpm=self._cfg.text_speed,
            cwpm=self._cfg.min_char_speed,
            codeType=self._cfg.code_type,
            spacing=self._cfg.spacing
            )
        if self._id_names_path:
            p = Path(self._id_names_path)
            p.resolve()
            if not p.is_file():
                log.warn("Resp ID:Names file not found. '{}'".format(self._id_names_path))
                self._id_names_path = None
                raise FileNotFoundError(p)
        if self._resp_spec_path:
            p = Path(self._resp_spec_path)
            p.resolve()
            if not p.is_file():
                log.warn("Resp spec file not found. '{}'".format(self._resp_spec_path))
                self._resp_spec_path = None
                raise FileNotFoundError(p)
            pass
            self._resp_proc = RespProcessor(self._oid1, self._sid, p, self._id_names, self._cfg.code_type, self._sender, self._from_resp_processor, self._shutdown)
            log.debug("Responder specification to use: {}".format(p), 1, dt="")
        return

    def _emit_local_code(self, code, char:Optional[str]=None):
        """
        Emit local code. That involves:
        1. Send code to the wire if connected

        This is used indirectly from the Response Processor to emit code once it
        determines it should be emitted.
        """
        if len(code) > 0 and (not (code[-1] == 2 or code[-1] == 1)): # special code for open/closed
            self._inet_breakin_open_cnt = 0         # reset the break in count on other key actions
        self._handle_sender_update(self._our_office_id)
        if self._connected and self._cfg.remote and self._internet:
            self._internet.write(code)
        return

    def _err_msg_handler(self, msg):  # type: (str|None) -> None
        if msg is not None:
            log.log("\nError: {}\n".format(msg), dt="")
        return

    def _status_msg_handler(self, msg):  # type: (str|None) -> None
        if msg is not None:
            log.log("\n{}\n".format(msg), dt="")
        return

    def _from_internet(self, code):
        """handle inputs received from the internet"""
        if self._connected:
            if not self._sender_current == self._our_office_id:
                if self._resp_proc:
                    self._resp_proc.code_received(code)
            if len(code) > 0:
                self._internet_station_active = True
                if code[-1] == 1:
                    self._internet_station_active = False
                    if self._resp_proc:
                        self._resp_proc.sender_closed()
                elif code[-1] == 2:
                    if self._resp_proc:
                        self._resp_proc.sender_opened(self._sender_current)
        return

    def _from_resp_processor(self, code, char):  # type: (list[int], str|None) -> None
        """
        Called by the Resp Processor.
        """
        if len(code) > 0:
            if code[-1] == 1: # special code for closer/circuit closed
                self._set_virtual_closer_closed(True)
                return
            elif code[-1] == 2: # special code for closer/circuit open
                self._set_virtual_closer_closed(False)
                return
            # disregard self._internet_station_active, as Resp Proc might send when active
            self._emit_local_code(code, char)
        return

    def _handle_sender_update(self, sender):
        """
        Handle a <<Current_Sender>> message by:
        1. Displaying the sender if new
        """
        if not self._sender_current == sender:
            self._sender_current = sender
            ts = ""
            if self._sender_dt:
                ts = time.strftime("%Y-%m-%d %I:%M:%S %p ")
            log.debug("", 1, dt="")
            log.debug(f"{ts}<<{self._sender_current}>>", 1, dt="")
        return

    def _print_start_info(self):
        cfgname = "Global" if not self._cfg.get_filepath() else self._cfg.get_filepath()
        log.debug("Using configuration: {}".format(cfgname), 1, dt="")
        if self._wire == 0:
            log.debug("Not connecting to a wire.", 1, dt="")
            log.debug("Our Station/Office: {}".format(self._our_office_id), 1, dt="")
        else:
            log.debug("Connecting to wire: {}".format(str(self._wire)), 1, dt="")
            log.debug("Connecting as Station/Office: {}".format(self._our_office_id), 1, dt="")
        log.debug("Our ID: {}".format(self._oid), 1, dt="")
        log.debug("Our Office: {}".format(self._oid1), 1, dt="")
        log.debug("Our Sine: {}".format(self._sid), 1, dt="")
        if self._resp_spec_path:
            log.debug("Responder operation will be controlled by specification: {}".format(self._resp_spec_path), 1, dt="")
        if self._id_names:
            log.debug("Responder ID:Names from: {}".format(self._id_names_path), 1, dt="")
        if self._resp_proc:
            log.debug("Responder Actions/Conditions:", 1, dt="")
            self._resp_proc.print_conditions("  ")
        return

    def _reader_callback(self, char, spacing):
        """
        Called by the Reader (Decoder) as code is decoded. The
        decoded text is fed to the Responder so it can collect
        input and process it for a possible response.
        """
        if self._sender_current == self._our_office_id:
            return
        # log.debug(f"_sender_current: {repr(self._sender_current)}", 6, dt="")
        # log.debug(f"_our_office_id: {repr(self._our_office_id)}", 6, dt="")

        if self._resp_proc:
            halfSpaces = min(max(int(2 * spacing + 0.5), 0), 10)
            fullSpace = False
            if halfSpaces > 0:
                halfSpaces -=1
            if halfSpaces >= 2:
                fullSpace = True
                halfSpaces = (halfSpaces - 1) // 2
            if fullSpace or halfSpaces > 0:
                self._resp_proc.activity(" ", spacing)
                spacing = 0
            self._resp_proc.activity(char, spacing)
        return

    def _set_local_loop_active(self, active):
        """
        Set local_loop_active state

        True: Key or Keyboard active (Circuit Closer OPEN)
        False: Circuit Closer (physical and virtual) CLOSED
        """
        self._local_loop_active = active
        return

    def _set_virtual_closer_closed(self, closed):
        """
        Handle change of Circuit Closer state.

        A state of:
        True: 'latch'
        False: 'unlatch'
        """
        if self._internet_station_active:
            if not closed:
                self._inet_breakin_open_cnt += 1
                if self._inet_breakin_open_cnt > 1:
                    # Break in to open wire
                    self._internet_station_active = False
            if self._internet_station_active:
                return
        code = LATCH_CODE if closed else UNLATCH_CODE
        if not self._internet_station_active:
            if self._cfg.local:
                if not closed:
                    self._handle_sender_update(self._our_office_id)
        if self._connected and self._cfg.remote and self._internet:
            self._internet.write(code)
        if len(code) > 0:
            if code[-1] == 1:
                # Unlatch (Key closed)
                self._set_local_loop_active(False)
            elif code[-1] == 2:
                # Latch (Key open)
                self._set_local_loop_active(True)
        return

def status_msg_handler(msg):
    log.log("\n{}\n".format(msg), dt="")
    return

def mrtc_from_args(gopts: Optional[_MrtcOptions] = None, options: Optional[Sequence[str]] = None, cfg: Optional[Config] = None) -> tuple[MrtCtrl, _MrtcOptions]:
    arg_parser = argparse.ArgumentParser(description="Morse Responder. "
        + "Receive from wire and possibly respond. Also, provide scheduled content.\nThe Global configuration is used except as overridden by options.",
        parents= [
            config2.sound_override,
            config2.sounder_override,
            config2.use_gpio_override,
            config2.use_serial_override,
            config2.serial_port_override,
            config2.station_override,
            config2.min_char_speed_override,
            config2.text_speed_override,
            config2.config_file_override,
            config2.logging_level_override,
            pkappargs.sender_datetime_override
        ],
        formatter_class=CustomHelpFormatter,
        exit_on_error=False
    )
    if gopts is None:
        gopts = _MrtcOptions()
    arg_parser.add_argument("--idnames", metavar="PATH-to-ID_NAMES", dest="id_names_path",
        help="File containing a list of 'ID NAME' pairs, one per line. Used to respond with full names.")
    arg_parser.add_argument("--sine", metavar="SINE", dest="sine",
        help="The Short ID (sine) to use (otherwise, first part of Station ID is used).")
    arg_parser.add_argument("--parsetest", metavar="SENTENCE", dest="parsetest",
        help="Parse the next argument as a sentence and list the parts identified, then exit. Helps with generating responses.")
    arg_parser.add_argument("resp_spec_path", nargs='?', metavar="(resp_spec_path | --parsetest SENTENCE)", type=str,
        help="Responder specification file path. (required if not running a test parse)")
    arg_parser.add_argument("wire", nargs='?', metavar="wire#", type=int,
        help="Wire to connect to. If specified, this is used rather than the configured wire.")

    args = arg_parser.parse_args(options)

    # --- Mutually Exclusive Argument Enforcement ---
    # Check if both or neither are provided
    if bool(args.resp_spec_path) == bool(args.parsetest):
        if args.resp_spec_path:
            arg_parser.error("If test parsing with '--parsetest SENTENCE' a resp_spec_path isn't used.")
        else:
            arg_parser.error("missing required input: provide a resp_spec_path or use '--parsetest SENTENCE'.")

    #
    # Before doing any real work, see if they just want to parse an example sentence
    #
    if args.parsetest:
        parser = SSParser()
        parsed_data = parser.parse(args.parsetest)
        print("")
        parser.print(parsed_data)
        sys.exit(0)

    cfg = config2.process_config_args(args, cfg)
    log.set_logging_level(cfg.logging_level)

    station = args.station if args.station is not None else cfg.station
    sid = args.sine if args.sine is not None else get_first_word(station)
    sender_dt = gopts.sender_dt or args.sender_dt
    gopts.sender_dt = sender_dt
    if sender_dt:
        log.debug("New sender listed with Date-Time", 1, dt="")
    wire = args.wire if args.wire else cfg.wire
    resp_spec_path = args.resp_spec_path
    id_names_path = args.id_names_path
    #

    mrtc = MrtCtrl(
        RESP_VERSION_TEXT,
            wire,
            cfg,
            station,
            sid,
            sender_dt,
            resp_spec_path,
            id_names_path
        )
    return (mrtc, gopts)



# ###################################################################
# 
# Main Code
#
# Creates a MRT Controller and starts it, then waits for completion.
#
# ###################################################################

if __name__ == "__main__":
    mrtc = None
    exit_status = 0
    try:
        # Main code
        log.debug(RESP_VERSION_TEXT, 1, dt="")
        log.debug("Python: {} on {}".format(sys.version, sys.platform), 1, dt="")
        log.debug("pykob: {}".format(VERSION), 1, dt="")
        log.debug("PySerial: {}".format(config.pyserial_version), 1, dt="")


        mrtc, goptions = mrtc_from_args()

        if mrtc:
            mrtc.start()
            mrtc.main_loop()
            mrtc = None
            exit_status = 0
        else:
            raise Exception("Could not initialize MRT or Selector.")
    except KeyboardInterrupt:
        exit_status = 0
    except FileNotFoundError as fnf:
        exit_status = 1
        log.error("File not found: {}".format(fnf.args[0]))
    except Exception as ex:
        exit_status = 3
        log.error("Error encountered: {}".format(ex))
        log.debug(traceback.format_exc(), 2)
    except SystemExit as se:
        if se.code == 0 or se.code is None:
            exit_status = 0
        else:
            exit_status = se.code
            log.debug(traceback.format_exc(), 3)
    finally:
        if mrtc:
            mrtc.exit()
        log.debug("", 1, dt="")
        log.debug("~73", 1, dt="")
        sleep(0.5)
        sys.exit(exit_status)
